"""factory-ai approval bridge for the factory_gate HITL pause (operator
architecture 2026-12-28): the G1 approval record lives in the factory-ai
approval store and the console Business card decides there via
approval.decide (CAS rowid). The parked gate registers one approval.request
row (action quote-approve, bound to the factory-ai project) and the engine
wait loop polls approval.list until the row flips. The factory-ai control
plane is JSON-RPC 2.0 on the loopback TCP face (default 127.0.0.1:11519),
same surface as the UDS socket. Every failure here degrades to the local
HITL flow (the pending card stays the decision surface) — never silently
allows."""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# factory-ai action vocabulary: G1 is the quote approval (factory-ai
# approvals.go gate actions; quote-approve is the G1 subject)
GATE_ACTION = "quote-approve"
GATE_SUBJECT_TYPE = "g1_quote"

_POLL_INTERVAL_SECONDS = 1.0


def gate_subject_hash(exec_id: str, node_id: str) -> str:
    # deterministic per run+node: one approval row per parked gate attempt,
    # crash-restarted runs re-derive the same subject until the decision lands
    return hashlib.sha256(f"{exec_id}:{node_id}".encode()).hexdigest()


def gate_factory_binding(exec_id: str, node_id: str, params: Dict[str, Any]) -> Optional[Dict[str, str]]:
    factory_api_url = str(params.get("factory_api_url") or "").strip()
    project_id = str(params.get("project_id") or "").strip()
    if not factory_api_url:
        # dispatchers that omit factory_api_url (the scheduler trigger, the
        # console per-lead dispatch) still bind via cowork's own env — the
        # bridge runs in-process here, so its config is authoritative
        import os

        factory_api_url = str(os.environ.get("FUSION_FACTORY_API_URL") or "").strip()
    if not factory_api_url or not project_id:
        return None
    return {
        "factory_api_url": factory_api_url,
        "project_id": project_id,
        "subject_hash": gate_subject_hash(exec_id, node_id),
    }


async def request_factory_approval(binding: Dict[str, str]) -> Optional[int]:
    # one approval row per parked gate; a transport or RPC failure returns
    # None and the local HITL card stays the only decision surface
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(
                binding["factory_api_url"].rstrip("/") + "/",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "approval.request",
                    "params": {
                        "subject_type": GATE_SUBJECT_TYPE,
                        "subject_hash": binding["subject_hash"],
                        "action": GATE_ACTION,
                        "project_id": binding["project_id"],
                    },
                },
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        logger.warning("factory gate approval.request failed (local HITL stays authoritative): %s", e)
        return None
    if "error" in payload:
        logger.warning("factory gate approval.request rpc error: %s", payload["error"])
        return None
    approval_id = (payload.get("result") or {}).get("id")
    try:
        return int(approval_id)
    except (TypeError, ValueError):
        logger.warning("factory gate approval.request returned no usable id: %r", approval_id)
        return None


async def poll_factory_decision(binding: Dict[str, str], approval_id: int) -> Optional[bool]:
    # True = approved, False = rejected, None = still pending (or unreadable —
    # None keeps waiting, a transient control-plane error never synthesizes a
    # decision)
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(
                binding["factory_api_url"].rstrip("/") + "/",
                json={"jsonrpc": "2.0", "id": 1, "method": "approval.list", "params": {}},
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        logger.debug("factory gate approval.list poll failed (keeping wait): %s", e)
        return None
    if "error" in payload:
        logger.warning("factory gate approval.list rpc error: %s", payload["error"])
        return None
    for row in (payload.get("result") or {}).get("approvals") or []:
        if int(row.get("id") or 0) != approval_id:
            continue
        status = str(row.get("status") or "")
        if status == "approved":
            return True
        if status == "rejected":
            return False
        return None
    logger.warning("factory gate approval row %s vanished from approval.list", approval_id)
    return None


async def poll_factory_decision_throttled(
    binding: Dict[str, str], approval_id: int, state: Dict[str, float]
) -> Optional[bool]:
    # engine wait loop polls at 0.05s; the control plane only needs 1 poll/s —
    # state ({"last": ts}) is owned by the caller per parked gate
    import time

    now = time.time()
    if now - state.get("last", 0.0) < _POLL_INTERVAL_SECONDS:
        return None
    state["last"] = now
    return await poll_factory_decision(binding, approval_id)


async def mirror_local_decision(binding: Dict[str, str], approval_id: Optional[int], approved: bool) -> None:
    # a decision taken on the local HITL card (cowork web fallback) must not
    # leave the factory-ai row pending forever — mirror it best-effort so the
    # ledger and the run agree whichever surface decided
    if approval_id is None:
        return
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(
                binding["factory_api_url"].rstrip("/") + "/",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "approval.decide",
                    "params": {"id": approval_id, "decision": "approve" if approved else "reject"},
                },
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        logger.warning("factory gate approval.decide mirror failed (ignored): %s", e)
        return
    if "error" in payload:
        logger.warning("factory gate approval.decide mirror rpc error: %s", payload["error"])
