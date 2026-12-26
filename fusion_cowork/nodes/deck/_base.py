# issue #823: shared production adapter wiring for workflow deck phase nodes.
from __future__ import annotations

import logging
import os
from collections.abc import Collection
from typing import Any

from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
from fusion_cowork.deck_pipeline.adapters.studio_http import StudioRoleAdapter
from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
from fusion_cowork.deck_pipeline.state import TERMINAL_STATES, DeckJobState, JobState
from fusion_cowork.engine.node import BaseNode, NodeResult, NodeStatus

logger = logging.getLogger(__name__)


def office_url(params: dict[str, Any]) -> str:
    return str(
        params.get("office_api_url") or os.environ.get("FUSION_OFFICE_API_URL") or "http://127.0.0.1:11492"
    ).rstrip("/")


class DeckPhaseNode(BaseNode):
    async def _execute_phase(self, inputs: dict[str, Any], phase_states: Collection[JobState]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        raw_state = params.get("deck_state")
        if not isinstance(raw_state, dict):
            return NodeResult(status=NodeStatus.FAILED, error="deck_state is required")
        try:
            state = DeckJobState(**raw_state)
        except Exception as exc:
            return NodeResult(status=NodeStatus.FAILED, error=f"invalid deck_state: {exc}")
        run_id = str(params.get("run_id") or state.job_id)
        office = OfficeHttpAdapter(
            base_url=office_url(params), trace_id=state.trace_id, tenant_id=state.tenant_id
        )
        studio = StudioRoleAdapter(
            trace_id=state.trace_id,
            tenant_id=state.tenant_id,
            job_id=state.site_job_id or state.job_id,
            artifact_fetcher=lambda url_path, _office=office: _office.fetch_artifact(url_path),
        )
        harness = HarnessLocalAdapter()
        store = CoworkRunStateStore(run_id=run_id)
        # issue #831: checkpointed resume — the store is the source of truth
        # after a crash. If a non-terminal checkpoint exists for this job,
        # resume from it (never rewind to INIT_TRIAGE, never clobber
        # accumulated context with the freshly passed state).
        try:
            checkpoint = await store.load(state.job_id)
        except Exception as exc:
            logger.warning(f"deck checkpoint load failed: job={state.job_id} error={exc}")
            checkpoint = None
        if checkpoint is not None and checkpoint.state not in TERMINAL_STATES:
            logger.info(
                f"deck resume from checkpoint: job={state.job_id} checkpoint={checkpoint.state.value}"
                f" passed={state.state.value}"
            )
            state = checkpoint
        orchestrator = DeckOrchestrator(office=office, studio=studio, harness=harness, store=store)
        try:
            await orchestrator.run_phase(state, phase_states)
        except Exception as exc:
            logger.error(f"deck phase failed: node={self.name} job={state.job_id} state={state.state} error={exc}")
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"deck phase {self.name} failed: {exc}",
                data={"deck_state": state.model_dump(mode="json"), "job_id": state.job_id},
            )
        finally:
            await office.aclose()
        logger.info(f"deck phase complete: node={self.name} job={state.job_id} state={state.state}")
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={
                "deck_state": state.model_dump(mode="json"),
                "job_id": state.job_id,
                "deck_id": state.deck_id or "",
                "revision": state.current_revision,
            },
            summary=f"{self.name}: {state.state.value}",
        )

    def get_params_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"office_api_url": {"type": "string", "default": ""}},
            "required": [],
        }
