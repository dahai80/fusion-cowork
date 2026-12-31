# Factory lead trigger (operator architecture 2026-12-29): the scheduling
# loop belongs to cowork — the workflow engine — never to factory-ai, which
# stays a passive ledger. This module polls factory-ai lead.export over the
# loopback HTTP control plane, selects scouted leads that carry a known
# budget (the operator budget filter cannot judge rows without one; they wait
# for the factory-ai backfill) and that have no factory-ai project binding
# yet, then dispatches one factory_ring run per lead in-process — the same
# template-resolution + runs.start path as POST /api/dispatch. Default OFF
# (FUSION_COWORK_FACTORY_TRIGGER=on). The G1 human gate is never bypassed:
# the ring always stops at gate_g1, and bidding stays human-approved.

from __future__ import annotations

import datetime
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Set

logger = logging.getLogger(__name__)

ENV_ENABLED = "FUSION_COWORK_FACTORY_TRIGGER"
ENV_INTERVAL = "FUSION_COWORK_FACTORY_TRIGGER_INTERVAL_MINUTES"
ENV_BATCH = "FUSION_COWORK_FACTORY_TRIGGER_BATCH"
ENV_TEAM = "FUSION_COWORK_FACTORY_TRIGGER_TEAM"
ENV_FACTORY_URL = "FUSION_FACTORY_API_URL"
ENV_WORKFLOW = "FUSION_COWORK_FACTORY_TRIGGER_WORKFLOW"
ENV_GUARD_URL = "FUSION_GUARD_URL"
ENV_TIMEOUT = "FUSION_COWORK_FACTORY_TRIGGER_TIMEOUT_SECONDS"
ENV_GATE_TTL_HOURS = "FUSION_COWORK_FACTORY_TRIGGER_GATE_TTL_HOURS"

DEFAULT_WORKFLOW = "factory_ring"
DEFAULT_INTERVAL_MINUTES = 30
DEFAULT_BATCH = 3
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_GATE_TTL_HOURS = 24

# Stages that mean "no downstream work has ever started for this lead".
# Everything else (analyzed/quote_drafted/bid_submitted/rejected/...) is
# either mid-pipeline or terminal — re-dispatching would duplicate work.
DISPATCHABLE_STAGES = {"", "scouted"}


@dataclass
class FactoryTriggerConfig:
    enabled: bool = False
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    batch_limit: int = DEFAULT_BATCH
    factory_api_url: str = ""
    workflow_id: str = DEFAULT_WORKFLOW
    studio_team: str = ""
    guard_url: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    # G1 auto-discard rule (2026-12-31): a pending quote-approve gate older
    # than this TTL is rejected and its lead tombstoned instead of piling up
    # as an invisible backlog. 0 disables the sweep.
    gate_ttl_hours: int = DEFAULT_GATE_TTL_HOURS

    @classmethod
    def from_env(cls, env: Dict[str, str] | None = None) -> FactoryTriggerConfig:
        e = dict(os.environ if env is None else env)
        raw_enabled = str(e.get(ENV_ENABLED, "")).strip().lower()

        def _int(key: str, default: int) -> int:
            try:
                return int(str(e.get(key, "")).strip() or default)
            except (TypeError, ValueError):
                return default

        def _float(key: str, default: float) -> float:
            try:
                return float(str(e.get(key, "")).strip() or default)
            except (TypeError, ValueError):
                return default

        return cls(
            enabled=raw_enabled in ("1", "on", "true", "yes"),
            interval_minutes=max(1, _int(ENV_INTERVAL, DEFAULT_INTERVAL_MINUTES)),
            batch_limit=max(1, _int(ENV_BATCH, DEFAULT_BATCH)),
            factory_api_url=str(e.get(ENV_FACTORY_URL, "")).strip().rstrip("/"),
            workflow_id=str(e.get(ENV_WORKFLOW, "")).strip() or DEFAULT_WORKFLOW,
            studio_team=str(e.get(ENV_TEAM, "")).strip(),
            guard_url=str(e.get(ENV_GUARD_URL, "")).strip().rstrip("/"),
            timeout_seconds=max(1.0, _float(ENV_TIMEOUT, DEFAULT_TIMEOUT_SECONDS)),
            gate_ttl_hours=max(0, _int(ENV_GATE_TTL_HOURS, DEFAULT_GATE_TTL_HOURS)),
        )


@dataclass
class LeadCandidate:
    lead_id: str
    canonical_id: str
    project_id: int | None
    title: str


def _budget_known(record: Dict[str, Any]) -> bool:
    budget = record.get("budget")
    if not isinstance(budget, dict):
        return False
    return any(budget.get(k) is not None for k in ("minimum", "maximum"))


def select_candidates(
    rows: Iterable[Dict[str, Any]],
    dispatched_lead_ids: Set[str],
    batch: int,
) -> List[LeadCandidate]:
    """Deterministic lead selection — pure function, no model involvement.

    A lead is dispatchable when: its export stage is scouted (or unannotated
    new intake), a budget is known, and factory-ai has no project bound to it
    yet (an existing project is the durable already-dispatched marker).
    """
    out: List[LeadCandidate] = []
    for row in rows:
        if len(out) >= max(1, batch):
            break
        lead_id = str(row.get("id") or "")
        stage = str(row.get("stage") or "")
        if not lead_id or lead_id in dispatched_lead_ids or stage not in DISPATCHABLE_STAGES:
            continue
        record = row.get("record")
        if not isinstance(record, dict) or not _budget_known(record):
            continue
        out.append(
            LeadCandidate(
                lead_id=lead_id,
                canonical_id=str(record.get("canonical_id") or row.get("canonical_id") or ""),
                project_id=record.get("project_id") if isinstance(record.get("project_id"), int) else None,
                title=str(record.get("title") or ""),
            )
        )
    return out


def _parse_wire_ts(raw: Any) -> float | None:
    # Wire timestamps are RFC3339 UTC ("...Z"). None on any unparsable value —
    # an undatable gate is never auto-discarded.
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


async def sweep_stale_gates(
    cfg: FactoryTriggerConfig,
    rpc: Callable[[str, Dict[str, Any]], Awaitable[Any]],
    approvals: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
    projects: List[Dict[str, Any]],
    now_ts: float | None = None,
) -> Dict[str, Any]:
    """G1 auto-discard rule (operator ruling 2026-12-31): a pending
    quote-approve gate the operator has not decided within the TTL is
    discarded — the gate is rejected and its lead tombstoned as rejected —
    instead of piling up as an invisible backlog. Unparsable timestamps and
    unrelated actions are never touched; gate_ttl_hours <= 0 disables.
    """
    out: Dict[str, Any] = {"rejected": [], "errors": []}
    if cfg.gate_ttl_hours <= 0:
        return out
    now = time.time() if now_ts is None else now_ts
    lead_canonical = {
        str(r.get("id")): str((r.get("record") or {}).get("canonical_id") or r.get("canonical_id") or "")
        for r in rows
        if isinstance(r, dict)
    }
    lead_by_project = {str(p.get("id")): str(p.get("lead_id") or "") for p in projects if isinstance(p, dict)}
    for approval in approvals:
        if not isinstance(approval, dict):
            continue
        if approval.get("status") != "pending" or approval.get("action") != "quote-approve":
            continue
        requested = _parse_wire_ts(approval.get("requested_at"))
        if requested is None or now - requested < cfg.gate_ttl_hours * 3600:
            continue
        approval_id = approval.get("id")
        try:
            await rpc("approval.decide", {"id": approval_id, "decision": "reject"})
        except Exception as exc:
            out["errors"].append(f"approval.decide {approval_id}: {exc}")
            continue
        canonical = lead_canonical.get(lead_by_project.get(str(approval.get("project_id") or ""), ""), "")
        if canonical:
            doc = json.dumps(
                {
                    "canonical_id": canonical,
                    "rejected_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "rejected_by": "gate-sweep",
                    "reason": f"discarded: G1 gate undecided for {cfg.gate_ttl_hours}h (auto-sweep rule)",
                    "last_stage": "",
                    "last_version": "",
                }
            )
            try:
                await rpc("stage.put", {"canonical_id": canonical, "stage": "rejected", "reject": doc})
            except Exception as exc:
                out["errors"].append(f"stage.put {canonical}: {exc}")
        out["rejected"].append(approval_id)
        logger.info(
            "factory lead trigger discarded stale G1 gate id=%s lead=%s (>%dh)",
            approval_id,
            canonical or "?",
            cfg.gate_ttl_hours,
        )
    return out


async def poll_once(
    cfg: FactoryTriggerConfig,
    rpc: Callable[[str, Dict[str, Any]], Awaitable[Any]],
    dispatch: Callable[[str, Dict[str, Any], Dict[str, Any]], Awaitable[Any]],
) -> Dict[str, Any]:
    """One trigger cycle: export -> select -> bind project -> dispatch ring.

    rpc(method, params) issues one factory-ai JSON-RPC call; dispatch(workflow_id,
    params, trace_context) starts one cowork run. Both are injected so tests run
    without sockets and the production wiring stays in web_api.
    """
    out: Dict[str, Any] = {"dispatched": [], "skipped_existing": [], "errors": []}
    if not cfg.enabled:
        return out
    if not cfg.studio_team or not cfg.factory_api_url:
        # fail visible: a silent no-op would look like the pipeline stalled again
        logger.warning(
            "factory lead trigger misconfigured: studio_team=%r factory_api_url=%r — cycle skipped",
            bool(cfg.studio_team),
            bool(cfg.factory_api_url),
        )
        return out

    export = await rpc("lead.export", {})
    rows = export.get("rows") if isinstance(export, dict) else None
    if not isinstance(rows, list):
        raise ValueError("factory-ai lead.export returned no rows array")
    # daemon project.list returns a bare JSON array (no {"projects": ...}
    # envelope) — accept both shapes so an envelope addition never breaks us
    raw_projects = await rpc("project.list", {})
    if isinstance(raw_projects, dict):
        projects = raw_projects.get("projects") or []
    elif isinstance(raw_projects, list):
        projects = raw_projects
    else:
        projects = []
    # Auto-discard sweep runs before selection so a gate backlog can never
    # outlive the TTL; a sweep failure must not block the dispatch cycle.
    try:
        approvals_res = await rpc("approval.list", {})
        approvals = approvals_res.get("approvals") if isinstance(approvals_res, dict) else []
        sweep = await sweep_stale_gates(cfg, rpc, approvals or [], rows, projects)
        if sweep["rejected"]:
            out["discarded_gates"] = sweep["rejected"]
        out["errors"].extend(sweep["errors"])
    except Exception as exc:
        logger.warning("factory lead trigger gate sweep skipped: %s", exc)

    bound_lead_ids = {str(p.get("lead_id")) for p in projects if p.get("lead_id")}

    # The durable already-dispatched marker is the factory-ai project binding:
    # a lead with a bound project is reported as skipped, then excluded from
    # dispatch. Batch cap counts actual dispatches, not skipped rows.
    dispatchable = select_candidates(rows, set(), cfg.batch_limit + len(bound_lead_ids))
    for candidate in dispatchable:
        if candidate.lead_id in bound_lead_ids:
            out["skipped_existing"].append(candidate.lead_id)
    dispatched_this_cycle: Set[str] = set()
    for candidate in [c for c in dispatchable if c.lead_id not in bound_lead_ids][: cfg.batch_limit]:
        if candidate.lead_id in dispatched_this_cycle:
            continue
        try:
            project = await rpc("project.create", {"lead_id": candidate.lead_id})
            project_id = str(project.get("id") or "")
            if not project_id:
                raise ValueError(f"factory-ai project.create returned no id for {candidate.lead_id}")
            params: Dict[str, Any] = {
                "project_ref": candidate.canonical_id,
                "project_id": project_id,
                "lead_id": candidate.lead_id,
                "studio_team": cfg.studio_team,
                # the parked factory_gate derives its daemon approval binding from
                # these two — without factory_api_url the G1 card never reaches
                # the Business page (2026-12-30 empty-page incident)
                "factory_api_url": cfg.factory_api_url,
            }
            if cfg.guard_url:
                params["guard_url"] = cfg.guard_url
            trace_context = {"source": "factory_lead_trigger", "lead_id": candidate.lead_id, "project_id": project_id}
            result = await dispatch(cfg.workflow_id, params, trace_context)
            dispatched_this_cycle.add(candidate.lead_id)
            out["dispatched"].append(candidate.lead_id)
            logger.info(
                "factory lead trigger dispatched lead=%s project=%s workflow=%s run=%s",
                candidate.lead_id,
                project_id,
                cfg.workflow_id,
                (result or {}).get("run_id", ""),
            )
        except Exception as exc:  # one bad lead never stops the batch
            logger.error("factory lead trigger dispatch failed lead=%s: %s", candidate.lead_id, exc)
            out["errors"].append({"lead_id": candidate.lead_id, "error": str(exc)})
    return out
