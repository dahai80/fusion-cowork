# V2.2.1 execution-gateway Task 11 — execution.* UDS surface on the desk daemon.
# Wires the durable CorrelationRegistry into DeskRPCServer:
#   execution.start     — persist correlation BEFORE dispatching the cowork
#                         workflow; response loss surfaces start_unknown
#                         (lookup only, never an immediate retry)
#   execution.lookup    — durable RunFact for (tenant_id, run_id)
#   execution.cancel    — tombstone first, then idempotent downstream cancel;
#                         transport errors are never treated as terminal
#   execution.capability— verified-executor records (fail-closed default: an
#                         unverified executor stays unsupported, never starts)
# Machine execution requires a factory-ai recorded verified capability; plain
# cowork.dispatch rejects a production block so commercial runs cannot bypass
# the registry.

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .correlation import (
    CancelledBeforeStart,
    CorrelationConflict,
    CorrelationRegistry,
    InvalidRequest,
    LockTimeout,
)

logger = logging.getLogger(__name__)

DEFAULT_CAPABILITIES_PATH = Path.home() / ".fusion-cowork" / "production_capabilities.json"
_START_FIELDS = (
    "tenant_id",
    "run_id",
    "contract_version",
    "milestone_id",
    "build_version",
    "executor",
    "budget_reservation_id",
    "input_hash",
    "policy_binding_hash",
)


# Durable verified-executor records, written only by explicit recording through
# the execution.capability verb. Read on every start — fail-closed: a missing
# file means nothing is verified.
# P7 decouple (issue #905, source of truth): this store is cowork-owned local
# state. It never reads factory-ai storage internals (tables, file layouts) —
# upstream records arrive ONLY through the documented execution.* UDS verbs.
# "factory-ai" below is the provenance label for records ingested that way,
# not a storage reference (contract test: tests/test_issue_905_p7_decouple.py).
class VerifiedCapabilityStore:
    def __init__(self, path: Optional[Path] = None):
        env = os.environ.get("FUSION_COWORK_PRODUCTION_CAPABILITIES")
        self.path = Path(path or env or DEFAULT_CAPABILITIES_PATH)
        self._lock = threading.Lock()

    def _load(self) -> List[Dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            # fail closed: unreadable store must not look like "all verified"
            logger.error("verified capability store unreadable (%s): %s", self.path, e)
            return []
        return [c for c in raw.get("capabilities", []) if isinstance(c, dict)]

    def is_verified(self, executor: str) -> bool:
        return any(cap.get("executor") == executor and cap.get("capability_hash") for cap in self._load())

    def record(self, executor: str, capability_hash: str, verified_at: str, source: str = "") -> Dict[str, Any]:
        with self._lock:
            caps = self._load()
            caps = [c for c in caps if c.get("executor") != executor]
            caps.append(
                {
                    "executor": executor,
                    "capability_hash": capability_hash,
                    "verified_at": verified_at,
                    "source": source or "factory-ai",
                }
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps({"capabilities": caps}, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        logger.info("verified capability recorded executor=%s hash=%s", executor, capability_hash)
        return dict(caps[-1])

    def list(self) -> List[Dict[str, Any]]:
        return self._load()


def install_execution_handlers(
    desk: Any,
    registry: CorrelationRegistry,
    capability_store: Optional[VerifiedCapabilityStore] = None,
) -> None:
    """Register execution.* JSON-RPC methods on a DeskRPCServer."""
    store = capability_store or VerifiedCapabilityStore()

    def _error(code: str, message: str, **extra: Any) -> Dict[str, Any]:
        out = {"error": message, "code": code}
        out.update(extra)
        return out

    async def _handle_execution_start(params: Dict[str, Any]) -> Dict[str, Any]:
        for field in _START_FIELDS:
            if field not in params or params[field] in (None, ""):
                return _error("bad_request", f"execution.start missing field: {field}")
        workflow_id = str(params.get("workflow_id", ""))
        if not workflow_id:
            return _error("bad_request", "execution.start requires workflow_id")
        request = {field: params[field] for field in _START_FIELDS}
        correlation = {"tenant_id": request["tenant_id"], "run_id": request["run_id"]}
        try:
            # phase 1: persist BEFORE any downstream dispatch
            started = registry.start(request)
        except (InvalidRequest, CorrelationConflict, CancelledBeforeStart, LockTimeout) as e:
            return _error(type(e).__name__, str(e))
        if started["state"] == "unsupported":
            logger.warning(
                "execution.start unsupported executor=%s tenant=%s run=%s",
                request["executor"],
                request["tenant_id"],
                request["run_id"],
            )
            return started
        if started["state"] != "registered":
            # replay / start_unknown — surface durable state, no new dispatch
            return started
        # phase 2: dispatch and record the outcome
        try:
            dispatched = await desk._handle_cowork_dispatch(
                {
                    "workflow_id": workflow_id,
                    "params": params.get("params") or {},
                    "trace_context": {
                        "correlation": correlation,
                        "budget_reservation_id": request["budget_reservation_id"],
                        "policy_binding_hash": request["policy_binding_hash"],
                    },
                }
            )
        except Exception as e:
            registry.mark_start_unknown(request["tenant_id"], request["run_id"])
            logger.error(
                "execution.start dispatch raised tenant=%s run=%s: %s", request["tenant_id"], request["run_id"], e
            )
            return _error(
                "start_unknown",
                f"start outcome unknown; lookup only: {e}",
                state="start_unknown",
                correlation=correlation,
            )
        if dispatched.get("code") or not dispatched.get("run_id"):
            registry.mark_start_unknown(request["tenant_id"], request["run_id"])
            logger.error(
                "execution.start dispatch failed tenant=%s run=%s: %s",
                request["tenant_id"],
                request["run_id"],
                dispatched.get("error"),
            )
            return _error(
                "start_unknown",
                f"start outcome unknown; lookup only: {dispatched.get('error')}",
                state="start_unknown",
                correlation=correlation,
            )
        executor_run_id = str(dispatched["run_id"])
        registry.mark_started(request["tenant_id"], request["run_id"], executor_run_id)
        logger.info(
            "execution.start dispatched tenant=%s run=%s executor_run=%s",
            request["tenant_id"],
            request["run_id"],
            executor_run_id,
        )
        return {
            "state": "started",
            "correlation": correlation,
            "executor": request["executor"],
            "executor_run_id": executor_run_id,
            "status_method": "cowork.run.status",
        }

    async def _handle_execution_lookup(params: Dict[str, Any]) -> Dict[str, Any]:
        tenant_id = str(params.get("tenant_id", ""))
        run_id = str(params.get("run_id", ""))
        if not tenant_id or not run_id:
            return _error("bad_request", "execution.lookup requires tenant_id and run_id")
        return registry.lookup(tenant_id, run_id)

    async def _handle_execution_cancel(params: Dict[str, Any]) -> Dict[str, Any]:
        tenant_id = str(params.get("tenant_id", ""))
        run_id = str(params.get("run_id", ""))
        if not tenant_id or not run_id:
            return _error("bad_request", "execution.cancel requires tenant_id and run_id")
        return registry.cancel(tenant_id, run_id)

    def _downstream_cancel(t: str, r: str) -> Dict[str, Any]:
        fact = registry.facts().get(f"{t}:{r}", {})
        executor_run_id = str(fact.get("executor_run_id", ""))
        if not executor_run_id:
            # unknown executor: never assume cancelled downstream
            return {"ok": False, "receipt": ""}
        try:
            ok = bool(desk._get_dispatch_registry().cancel(executor_run_id))
            return {"ok": ok, "receipt": executor_run_id if ok else ""}
        except Exception as e:
            logger.error("execution.cancel downstream failed tenant=%s run=%s (%s): %s", t, r, executor_run_id, e)
            return {"ok": False, "receipt": ""}

    if registry.cancel_adapter is None:
        registry.cancel_adapter = _downstream_cancel

    async def _handle_execution_capability(params: Dict[str, Any]) -> Dict[str, Any]:
        record = params.get("record")
        if record is not None:
            if not isinstance(record, dict):
                return _error("bad_request", "record must be a JSON object")
            executor = str(record.get("executor", ""))
            capability_hash = str(record.get("capability_hash", ""))
            verified_at = str(record.get("verified_at", ""))
            if not executor or not capability_hash or not verified_at:
                return _error(
                    "bad_request",
                    "record requires executor, capability_hash and verified_at",
                )
            entry = store.record(executor, capability_hash, verified_at, str(record.get("source", "")))
            return {"recorded": True, "capability": entry}
        return {"capabilities": store.list()}

    desk._handlers["execution.start"] = _handle_execution_start
    desk._handlers["execution.lookup"] = _handle_execution_lookup
    desk._handlers["execution.cancel"] = _handle_execution_cancel
    desk._handlers["execution.capability"] = _handle_execution_capability
    logger.info("execution.* handlers installed (registry=%s capabilities=%s)", registry.path, store.path)
