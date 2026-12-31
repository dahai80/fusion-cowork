# issue #899 (P7 settlement): factory main-loop nodes — scout / admit / G1 gate /
# bid / build / deliver / accept. issue #902 extends the ring: the admit stage can
# delegate to the fusion-guard material gate (flow#8 admit semantics) and a watch
# stage observes delivery. Cowork orchestrates; it owns no business state:
#   - stage results come from a fixtures dir (offline acceptance), the fusion-guard
#     material gate (admit only, flow#8), or the factory-ai gateway face (live,
#     registered per settlement plan P7) — never computed here
#   - every transition records one evidence event via fusion-evidence (live) or a
#     local evidence.jsonl journal (fixture mode) — a stage that cannot record
#     evidence fails visibly, never succeeds silently; a guard blocked_scope ALSO
#     records its reject evidence event before failing visibly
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

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeConfig, NodeResult, NodeStatus, register_node

logger = logging.getLogger(__name__)

STAGES = ("scout", "admit", "build", "deliver", "accept", "watch")
EVIDENCE_KIND_STAGE = "factory.stage"
EVIDENCE_KIND_GATE = "factory.gate"


class GuardMaterialBlocked(RuntimeError):
    # flow#8 admit semantics: guard said blocked_scope — the reject evidence event
    # is recorded first, then the stage fails visibly (never silent, never retried)
    def __init__(self, decision: str, reason: str):
        super().__init__(f"guard material gate blocked: decision={decision} reason={reason}")
        self.decision = decision
        self.reason = reason


def _env_url(name: str) -> str:
    return str(os.environ.get(name) or "").strip().rstrip("/")


async def _post_json(
    url: str, payload: Dict[str, Any], timeout: float = 10.0, headers: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    import httpx

    # trust_env=False: every consumer of this helper targets a loopback service;
    # honoring the system proxy returned 502 for 127.0.0.1 on macOS (issue #916)
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        resp = await client.post(url, json=payload, headers=headers or {})
        resp.raise_for_status()
        return resp.json()


def _evidence_bearer_token() -> str:
    # fusion-evidence HTTP plane auth (issue #916): same shared secret as the UDS
    # surface, from FUSION_EVIDENCE_TOKEN or a 0600 token file via
    # FUSION_EVIDENCE_TOKEN_FILE. Never logged.
    token = str(os.environ.get("FUSION_EVIDENCE_TOKEN") or "").strip()
    if token:
        return token
    token_file = str(os.environ.get("FUSION_EVIDENCE_TOKEN_FILE") or "").strip()
    if token_file:
        with open(token_file, encoding="utf-8") as fh:
            return fh.read().strip()
    return ""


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
        token = _evidence_bearer_token()
        if not token:
            raise RuntimeError(
                "fusion-evidence HTTP plane requires auth: set FUSION_EVIDENCE_TOKEN or FUSION_EVIDENCE_TOKEN_FILE"
            )
        resp = await _post_json(
            f"{evidence_url}/v1/evidence/append",
            {"kind": event["kind"], "facts": event["facts"]},
            headers={"Authorization": f"Bearer {token}"},
        )
        return {"sink": "fusion-evidence", "event_id": resp.get("event_id"), "chain_hash": resp.get("chain_hash")}
    return None


# Target architecture (user decision 2026-12-28): work stages drive agent-studio
# members directly (TeamCallNode helpers) — factory-ai run.dispatch is retired
# from the execution path. scout/watch stay factory-ai reads (ledger), admit
# stays guard.
STUDIO_WORK_STAGES = frozenset({"bid", "build", "deliver", "accept"})

# Vocab unification (2026-12-29 user decision): the agent-studio business team
# names its members after the ledger roles, not the raw ring stage names — one
# vocabulary across factory-ai lead_stage_state, the console workbench roles and
# the studio team. This map is the ONLY place ring stage -> member is decided.
STAGE_MEMBER = {
    "bid": "bidder",
    "build": "builder",
    "deliver": "deliverer",
    "accept": "acceptor",
}


class _FactoryStageBase(BaseNode):
    # shared stage adapter: fixture file or factory-ai API for the stage result,
    # then exactly one evidence event for the transition
    stage = ""

    def _uses_studio(self, params: Dict[str, Any]) -> bool:
        return self.stage in STUDIO_WORK_STAGES and any(
            str(params.get(key) or "").strip() for key in ("studio_url", "studio_team", "studio_member")
        )

    @property
    def requires_local_studio(self) -> bool:
        return self._uses_studio(self.config.params)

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
                "guard_url": {
                    "type": "string",
                    "description": "fusion-guard base URL — admit stage only (flow#8 material gate); defaults to FUSION_GUARD_URL",
                },
                "evidence_url": {
                    "type": "string",
                    "description": "fusion-evidence base URL (live mode); defaults to FUSION_EVIDENCE_URL; auth via FUSION_EVIDENCE_TOKEN or FUSION_EVIDENCE_TOKEN_FILE",
                },
                "payload": {
                    "type": "object",
                    "description": "Stage payload forwarded to factory-ai in live mode and into the evidence facts",
                },
            },
        }

    def _resolve_urls(self, params: Dict[str, Any]) -> Dict[str, str]:
        guard_param = str(params.get("guard_url") or "").strip()
        return {
            "fixtures_dir": str(params.get("fixtures_dir") or "").strip(),
            "factory_api_url": str(params.get("factory_api_url") or "").strip() or _env_url("FUSION_FACTORY_API_URL"),
            # explicit guard_url param wins over fixtures for admit; the env fallback
            # only fills in when fixture mode is off, so ambient FUSION_GUARD_URL can
            # never silently hijack an offline acceptance run
            "guard_url": guard_param or _env_url("FUSION_GUARD_URL"),
            "guard_explicit": str(bool(guard_param)),
            "evidence_url": str(params.get("evidence_url") or "").strip() or _env_url("FUSION_EVIDENCE_URL"),
        }

    async def _guard_admit_result(self, params: Dict[str, Any], guard_url: str) -> Dict[str, Any]:
        # flow#8 admit node semantics: POST /v1/admit/material (guard#62 contract),
        # blocked_scope fails visibly AFTER the reject evidence event is recorded
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        facts = payload.get("facts") if isinstance(payload.get("facts"), dict) else payload
        body = {
            "tenant_id": str(payload.get("tenant_id") or "default"),
            "source": str(payload.get("source") or "cowork-factory-ring"),
            "kind": str(payload.get("kind") or "acquisition_material"),
            "facts": facts,
        }
        resp = await _post_json(f"{guard_url}/v1/admit/material", body)
        decision = str(resp.get("decision") or "")
        if decision in ("blocked_scope", "blocked"):
            raise GuardMaterialBlocked(decision, str(resp.get("reason") or resp.get("blocked_scope") or ""))
        if decision not in ("admit", "admitted"):
            raise RuntimeError(f"guard material gate returned unknown decision: {decision!r}")
        return {"source": "guard", "result": resp}

    async def _studio_result(self, params: Dict[str, Any], studio_url: str) -> Dict[str, Any] | NodeResult:
        from fusion_cowork.nodes.ecosystem.team_node import TeamCallNode, configured_studio_url

        if studio_url and studio_url.rstrip("/") != configured_studio_url():
            raise RuntimeError("Factory studio_url must match the trusted FUSION_AGENT_STUDIO_URL")
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        project_ref = str(payload.get("project_id") or payload.get("lead_id") or "")
        caller = TeamCallNode(
            config=NodeConfig(
                params={
                    "team": str(params.get("studio_team") or "").strip(),
                    "member": str(params.get("studio_member") or "").strip() or STAGE_MEMBER[self.stage],
                    "work_item_id": project_ref,
                    "workflow_run_id": project_ref,
                    "stage_id": self.id,
                    "task_title": f"Factory ring stage {self.stage}",
                    "task_desc": json.dumps(payload, ensure_ascii=False),
                    # Keep business identifiers separate from Studio authority fields.
                    "trace_context": {
                        "source": "factory_ring",
                        "stage": self.stage,
                        "factory_project_ref": str(payload.get("project_id") or ""),
                        "lead_id": str(payload.get("lead_id") or ""),
                    },
                    "timeout": params.get("studio_timeout") or 600.0,
                    "poll_interval": params.get("studio_poll_interval") or 0.1,
                    "brief": {
                        "objective": f"Execute factory ring stage {self.stage}",
                        "output_format": "Return a stage outcome summary and artifact references",
                        "tool_guidance": "Use only the tools authorized for the assigned Studio member",
                        "boundaries": "Stay within the approved project and current factory stage",
                        "token_budget": 12000,
                        "concurrency": 1,
                        "depth": 1,
                    },
                }
            )
        )
        outcome = await caller.execute({})
        if outcome.status != NodeStatus.SUCCESS:
            return outcome
        return {"source": "studio", "result": outcome.data}

    async def _stage_result(self, params: Dict[str, Any], urls: Dict[str, str]) -> Dict[str, Any] | NodeResult:
        if (
            self.stage == "admit"
            and urls["guard_url"]
            and (urls["guard_explicit"] == "True" or not urls["fixtures_dir"])
        ):
            return await self._guard_admit_result(params, urls["guard_url"])
        # explicit studio params win for work stages (never ambient env — an
        # ambient FUSION_AGENT_STUDIO_URL must not hijack offline fixture runs)
        if self._uses_studio(params):
            return await self._studio_result(params, str(params.get("studio_url") or "").strip())
        fixture = Path(urls["fixtures_dir"]) / f"{self.stage}.json" if urls["fixtures_dir"] else None
        if fixture and fixture.is_file():
            return {"source": "fixture", "result": json.loads(fixture.read_text(encoding="utf-8"))}
        if self.stage in STUDIO_WORK_STAGES and urls["factory_api_url"]:
            raise RuntimeError(
                f"factory stage '{self.stage}' no longer routes through factory-ai run.dispatch: "
                f"configure studio_team/studio_member (agent-studio direct) or fixtures_dir for offline runs"
            )
        if urls["factory_api_url"]:
            payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
            if self.stage == "admit":
                # the stage proxy forwards payload fields verbatim into
                # guard.admit.material — a bare run payload would reach guard
                # with kind="" and fail blocked_scope unknown_scope; send the
                # same material contract defaults the direct guard path uses
                payload = {
                    "tenant_id": str(payload.get("tenant_id") or "default"),
                    "source": str(payload.get("source") or "cowork-factory-ring"),
                    "kind": str(payload.get("kind") or "acquisition_material"),
                    "facts": payload.get("facts") if isinstance(payload.get("facts"), dict) else payload,
                }
            # the analyze leg is an LLM round trip inside domain-factory
            # (lead.analyze) — the default 10s HTTP timeout kills it
            # mid-generation (observed live 2026-12-31, run 3435eff03d8c)
            stage_timeout = float(params.get("stage_timeout") or (120.0 if self.stage == "analyze" else 10.0))
            result = await _post_json(
                f"{urls['factory_api_url']}/v1/factory/stages/{self.stage}", {"payload": payload}, timeout=stage_timeout
            )
            return {"source": "factory-api", "result": result}
        if fixture:
            raise FileNotFoundError(f"factory stage '{self.stage}' fixture missing: {fixture}")
        raise RuntimeError(
            f"factory stage '{self.stage}' has no source: set studio_team/studio_member (agent-studio direct), "
            f"fixtures_dir (+ {self.stage}.json for offline runs), or factory_api_url "
            f"(FUSION_FACTORY_API_URL; admit also accepts guard_url / FUSION_GUARD_URL)"
        )

    async def _stage_evidence_event(self, params: Dict[str, Any], stage_out: Dict[str, Any]) -> Dict[str, Any]:
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        return {
            "kind": EVIDENCE_KIND_STAGE,
            "facts": {"stage": self.stage, "source": stage_out["source"], "payload": payload},
        }

    async def _record_reject_evidence(
        self, params: Dict[str, Any], urls: Dict[str, str], blocked: GuardMaterialBlocked
    ) -> str:
        # flow#8: a blocked_scope admit still records its reject evidence event before
        # the visible failure — the chain shows WHY the material was rejected
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        event = {
            "kind": EVIDENCE_KIND_STAGE,
            "facts": {
                "stage": self.stage,
                "source": "guard",
                "decision": blocked.decision,
                "reason": blocked.reason,
                "payload": payload,
            },
        }
        try:
            evidence = await _record_evidence(event, urls["fixtures_dir"], urls["evidence_url"])
        except Exception as e:
            return f" (reject evidence recording also failed: {e})"
        if evidence is None:
            return " (reject evidence recording skipped: no evidence sink configured)"
        return ""

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        urls = self._resolve_urls(params)
        try:
            stage_out = await self._stage_result(params, urls)
        except GuardMaterialBlocked as blocked:
            logger.warning("factory stage %s blocked by guard: %s", self.stage, blocked)
            note = await self._record_reject_evidence(params, urls, blocked)
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"{blocked}{note}",
                summary=f"stage {self.stage} blocked by guard material gate",
            )
        except Exception as e:
            logger.warning("factory stage %s failed: %s", self.stage, e)
            return NodeResult(status=NodeStatus.FAILED, error=str(e), summary=f"stage {self.stage} failed")
        if isinstance(stage_out, NodeResult):
            return stage_out
        event = await self._stage_evidence_event(params, stage_out)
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
            "analyze",
            "analyze",
            "工厂分析",
            "Factory analyze stage — analyst scoring + quote draft inside domain-factory (lead.analyze), records evidence (2026-12-31 Scout->Bidder automation)",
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
        (
            "watch",
            "watch",
            "工厂盯单",
            "Factory watch stage — delivery watch observation from factory-ai or fixtures, records evidence (read-only)",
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
