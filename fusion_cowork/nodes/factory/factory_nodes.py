# issue #899 (P7 settlement): factory main-loop nodes — scout / admit / G1 gate /
# bid / build / deliver / accept. Cowork orchestrates; it owns no business state:
#   - stage results come from a fixtures dir (offline acceptance) or the factory-ai
#     gateway face (live, registered per settlement plan P7) — never computed here
#   - every transition records one evidence event via fusion-evidence (live) or a
#     local evidence.jsonl journal (fixture mode) — a stage that cannot record
#     evidence fails visibly, never succeeds silently
#   - G1 gate + bid are HIGH_RISK nodes: HITL pause-on-pending (#187) makes every
#     bid require an explicit per-project human approval; a denied gate fails the
#     run visibly. No automatic/batch/scheduled bidding exists on this path.
#   - these nodes never touch run.dispatch (P1A/P1B constraint) and never read or
#     write mailboxes (email collection stays read-only in the channel plane)

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus, register_node

logger = logging.getLogger(__name__)

STAGES = ("scout", "admit", "build", "deliver", "accept")
EVIDENCE_KIND_STAGE = "factory.stage"
EVIDENCE_KIND_GATE = "factory.gate"


def _env_url(name: str) -> str:
    return str(os.environ.get(name) or "").strip().rstrip("/")


async def _post_json(url: str, payload: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    import httpx

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        return resp.json()


def _append_evidence_jsonl(path: Path, event: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


async def _record_evidence(event: Dict[str, Any], fixtures_dir: str, evidence_url: str) -> Optional[Dict[str, Any]]:
    if fixtures_dir:
        path = Path(fixtures_dir) / "evidence.jsonl"
        _append_evidence_jsonl(path, event)
        return {"sink": "jsonl", "path": str(path)}
    if evidence_url:
        resp = await _post_json(f"{evidence_url}/v1/evidence/append", {"kind": event["kind"], "facts": event["facts"]})
        return {"sink": "fusion-evidence", "event_id": resp.get("event_id"), "chain_hash": resp.get("chain_hash")}
    return None


class _FactoryStageBase(BaseNode):
    # shared stage adapter: fixture file or factory-ai API for the stage result,
    # then exactly one evidence event for the transition
    stage = ""

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "fixtures_dir": {
                    "type": "string",
                    "description": "Offline acceptance mode: read <dir>/<stage>.json as the stage result and append evidence to <dir>/evidence.jsonl",
                },
                "factory_api_url": {
                    "type": "string",
                    "description": "factory-ai gateway base URL (live mode); defaults to FUSION_FACTORY_API_URL",
                },
                "evidence_url": {
                    "type": "string",
                    "description": "fusion-evidence base URL (live mode); defaults to FUSION_EVIDENCE_URL",
                },
                "payload": {
                    "type": "object",
                    "description": "Stage payload forwarded to factory-ai in live mode and into the evidence facts",
                },
            },
        }

    def _resolve_urls(self, params: Dict[str, Any]) -> Dict[str, str]:
        return {
            "fixtures_dir": str(params.get("fixtures_dir") or "").strip(),
            "factory_api_url": str(params.get("factory_api_url") or "").strip() or _env_url("FUSION_FACTORY_API_URL"),
            "evidence_url": str(params.get("evidence_url") or "").strip() or _env_url("FUSION_EVIDENCE_URL"),
        }

    async def _stage_result(self, params: Dict[str, Any], urls: Dict[str, str]) -> Dict[str, Any]:
        if urls["fixtures_dir"]:
            fixture = Path(urls["fixtures_dir"]) / f"{self.stage}.json"
            if not fixture.is_file():
                raise FileNotFoundError(f"factory stage '{self.stage}' fixture missing: {fixture}")
            return {"source": "fixture", "result": json.loads(fixture.read_text(encoding="utf-8"))}
        if urls["factory_api_url"]:
            payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
            result = await _post_json(f"{urls['factory_api_url']}/v1/factory/stages/{self.stage}", {"payload": payload})
            return {"source": "factory-api", "result": result}
        raise RuntimeError(
            f"factory stage '{self.stage}' has no source: set fixtures_dir or factory_api_url (FUSION_FACTORY_API_URL)"
        )

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        urls = self._resolve_urls(params)
        try:
            stage_out = await self._stage_result(params, urls)
        except Exception as e:
            logger.warning("factory stage %s failed: %s", self.stage, e)
            return NodeResult(status=NodeStatus.FAILED, error=str(e), summary=f"stage {self.stage} failed")
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        event = {
            "kind": EVIDENCE_KIND_STAGE,
            "facts": {"stage": self.stage, "source": stage_out["source"], "payload": payload},
        }
        try:
            evidence = await _record_evidence(event, urls["fixtures_dir"], urls["evidence_url"])
        except Exception as e:
            logger.warning("factory stage %s evidence recording failed: %s", self.stage, e)
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"stage '{self.stage}' executed but evidence recording failed: {e}",
                summary=f"stage {self.stage} evidence failed",
            )
        if evidence is None:
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"stage '{self.stage}' has no evidence sink: set fixtures_dir or evidence_url (FUSION_EVIDENCE_URL)",
                summary=f"stage {self.stage} evidence missing",
            )
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"stage": self.stage, "result": stage_out["result"], "evidence": evidence},
            summary=f"stage {self.stage} ok ({stage_out['source']}, evidence recorded)",
        )


def _make_stage_class(stage: str, suffix: str, display: str, node_description: str):
    # built via type(): class-body name resolution (LOAD_NAME) skips closure cells,
    # so a class-literal `name = f"factory_{suffix}"` would not see the loop vars
    cls = type(
        f"Factory{suffix.capitalize()}Node",
        (_FactoryStageBase,),
        {
            "name": f"factory_{suffix}",
            "display_name": display,  # i18n: user-facing
            "category": NodeCategory.FUSION_ECOSYSTEM,
            "description": node_description,
            "icon": "🏭",
            "default_label": display,  # i18n: user-facing
            "stage": stage,
        },
    )
    return register_node(cls)


# register_node keys the registry by class.name — the factory function gives each
# stage its own class object so the six adapters do not collide
def _build_stage_classes() -> None:
    specs = [
        (
            "scout",
            "scout",
            "工厂侦察",
            "Factory scout stage — reads the scout source (channel plane) or fixtures, records evidence",
        ),
        (
            "admit",
            "admit",
            "工厂准入",
            "Factory admit stage — material admission result from guard/factory-ai or fixtures, records evidence",
        ),
        (
            "build",
            "build",
            "工厂构建",
            "Factory build stage — build result from factory-ai or fixtures, records evidence",
        ),
        (
            "deliver",
            "deliver",
            "工厂交付",
            "Factory deliver stage — delivery result from factory-ai or fixtures, records evidence",
        ),
        (
            "accept",
            "accept",
            "工厂验收",
            "Factory accept stage — acceptance result from factory-ai or fixtures, records evidence",
        ),
        (
            "bid",
            "bid",
            "工厂投标",
            "Factory bid stage — HIGH_RISK: requires explicit human G1 approval before the bid executes",
        ),
    ]
    for stage, suffix, display, description in specs:
        _make_stage_class(stage, suffix, display, description)


_build_stage_classes()


@register_node
class FactoryGateNode(BaseNode):
    # G1 human approval gate. HIGH_RISK (permission_manager): with HITL pause ON
    # (default, #187) execution pauses at this node until an explicit human
    # decision; a denial marks the step DENIED and fails the run visibly. The
    # node body only runs AFTER approval — it records the gate evidence event.
    name = "factory_gate"
    display_name = "工厂G1审批门"  # i18n: user-facing
    category = NodeCategory.FUSION_ECOSYSTEM
    description = (
        "G1 human approval gate — pauses the run for an explicit per-project human decision; denial fails visibly"
    )
    icon = "🚧"
    default_label = "G1审批门"  # i18n: user-facing

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "project_ref": {"type": "string", "description": "Project reference this G1 decision applies to"},
                "fixtures_dir": {
                    "type": "string",
                    "description": "Fixture mode: append evidence to <dir>/evidence.jsonl",
                },
                "evidence_url": {
                    "type": "string",
                    "description": "fusion-evidence base URL; defaults to FUSION_EVIDENCE_URL",
                },
            },
            "required": ["project_ref"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        project_ref = str(params.get("project_ref") or "").strip()
        if not project_ref:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="factory_gate requires project_ref",
                summary="G1 gate missing project_ref",
            )
        fixtures_dir = str(params.get("fixtures_dir") or "").strip()
        evidence_url = str(params.get("evidence_url") or "").strip() or _env_url("FUSION_EVIDENCE_URL")
        event = {"kind": EVIDENCE_KIND_GATE, "facts": {"gate": "G1", "project_ref": project_ref}}
        try:
            evidence = await _record_evidence(event, fixtures_dir, evidence_url)
        except Exception as e:
            logger.warning("factory gate G1 evidence recording failed: %s", e)
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"G1 gate approved but evidence recording failed: {e}",
                summary="G1 gate evidence failed",
            )
        if evidence is None:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="G1 gate has no evidence sink: set fixtures_dir or evidence_url (FUSION_EVIDENCE_URL)",
                summary="G1 gate evidence missing",
            )
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"gate": "G1", "project_ref": project_ref, "approved": True, "evidence": evidence},
            summary=f"G1 gate approved for {project_ref} (evidence recorded)",
        )
