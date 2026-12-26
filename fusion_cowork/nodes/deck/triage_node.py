# issue #823: deterministic triage and DeckAST schema discovery.
from __future__ import annotations

import logging
import os
import re
import uuid
from typing import Any

from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
from fusion_cowork.deck_pipeline.adapters.studio_http import StudioRoleAdapter
from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus, register_node

logger = logging.getLogger(__name__)

_RESEARCH_RE = re.compile(
    r"深度调研|调研|研究一下|检索.*论文|最新论文|行业.*实践|竞品.*分析|文献|research|survey|investigate", re.I
)
_ARTIFACT_RE = re.compile(r"报告|研报|PPT|ppt|幻灯片|演示|白皮书|deck|report|slides?", re.I)


def _route_mode(prompt: str) -> str:
    return "deep_research" if _RESEARCH_RE.search(prompt) and _ARTIFACT_RE.search(prompt) else "direct_authoring"


def _office_url(params: dict[str, Any]) -> str:
    return str(
        params.get("office_api_url") or os.environ.get("FUSION_OFFICE_API_URL") or "http://127.0.0.1:11492"
    ).rstrip("/")


@register_node
class DeckTriageNode(BaseNode):
    name = "deck_triage"
    display_name = "Deck triage"
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Classify deck research intent and fetch the DeckAST schema"
    icon = "deck"
    default_label = "Deck triage"

    def get_params_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "office_api_url": {"type": "string", "default": ""},
                "route_mode": {"type": "string", "enum": ["deep_research", "direct_authoring"], "default": ""},
            },
            "required": [],
        }

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        prompt = str(params.get("task_prompt") or params.get("request") or "").strip()
        if not prompt:
            return NodeResult(status=NodeStatus.FAILED, error="task_prompt is required")
        explicit_route = str(params.get("route_mode") or "")
        route = explicit_route if explicit_route in ("deep_research", "direct_authoring") else _route_mode(prompt)
        prior_state = dict(params.get("deck_state") or {})
        gates_human = params.get("gates_human", False)
        if isinstance(gates_human, str):
            # issue #823: site may deliver the template param as a string after ${param.*} substitution
            gates_human = gates_human.strip().lower() not in ("", "false", "0", "no", "off")
        state = DeckJobState(
            **prior_state,
            job_id=str(params.get("job_id") or f"deck-{uuid.uuid4().hex}"),
            user_prompt=prompt,
            route_mode=route,
            trace_id=str(params.get("trace_id") or ""),
            gates_human=bool(gates_human),
            # issue #907: authenticated caller identity from the site session
            # contract (never a browser-supplied claim).
            tenant_id=str(params.get("caller_tenant_id") or prior_state.get("tenant_id") or ""),
            owner_id=str(params.get("caller_owner_id") or prior_state.get("owner_id") or ""),
            site_job_id=str(params.get("site_job_id") or prior_state.get("site_job_id") or ""),
            state=JobState.INIT_TRIAGE,
        )
        if prior_state.get("started_monotonic"):
            state.started_monotonic = float(prior_state["started_monotonic"])
        office = OfficeHttpAdapter(base_url=_office_url(params), trace_id=state.trace_id, tenant_id=state.tenant_id)
        orchestrator = DeckOrchestrator(
            office=office,
            studio=StudioRoleAdapter(
                trace_id=state.trace_id,
                tenant_id=state.tenant_id,
                job_id=state.site_job_id or state.job_id,
                artifact_fetcher=lambda url_path, _office=office: _office.fetch_artifact(url_path),
            ),
            harness=HarnessLocalAdapter(),
            store=CoworkRunStateStore(run_id=str(params.get("run_id") or state.job_id)),
        )
        await orchestrator._save(state)
        try:
            state = await orchestrator.run_phase(state, [JobState.INIT_TRIAGE])
        except Exception as exc:
            logger.error(f"deck triage schema fetch failed: job={state.job_id} error={exc}")
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"deck schema fetch failed: {exc}",
                data={"deck_state": state.model_dump(mode="json")},
            )
        finally:
            await office.aclose()
        logger.info(f"deck triage complete: job={state.job_id} route={state.route_mode} trace={state.trace_id or '-'}")
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"deck_state": state.model_dump(mode="json"), "job_id": state.job_id, "route_mode": state.route_mode},
            summary=f"deck route={state.route_mode}",
        )
