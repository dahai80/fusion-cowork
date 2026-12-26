# V2.2.1 execution-gateway Task 11 — durable commercial correlation registry.
# Execution-capability contract: every commercial run is keyed by
# (tenant_id, run_id) and persisted BEFORE any downstream dispatch. Same key +
# same input replays the original run; same key + different input is a conflict;
# a cancel tombstone always wins over new starts; start response loss becomes
# start_unknown and only lookup may proceed (no immediate retry). Records live
# in their own atomic JSON store (tmp + fsync + rename), never in work-item
# labels. Readers take an unlocked snapshot; writers serialize on a cross-process
# flock with a visible timeout — timeouts fail closed and leak nothing.

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

STATE_REGISTERED = "registered"
STATE_STARTED = "started"
STATE_START_UNKNOWN = "start_unknown"
STATE_TERMINAL = "terminal"
STATE_CANCELLED = "cancelled"
STATE_UNSUPPORTED = "unsupported"

REQUIRED_START_FIELDS = (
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


class CorrelationError(Exception):
    """Base class — callers match subclasses, never raw strings."""


class InvalidRequest(CorrelationError):
    pass


class CorrelationConflict(CorrelationError):
    pass


class CancelledBeforeStart(CorrelationError):
    pass


class StartUnknown(CorrelationError):
    """Start outcome is unknown; only correlation lookup may proceed."""


class LockTimeout(CorrelationError):
    pass


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _input_fingerprint(req: Dict[str, Any]) -> str:
    parts = [
        str(req["contract_version"]),
        str(req["milestone_id"]),
        str(req["build_version"]),
        str(req["executor"]),
        str(req["budget_reservation_id"]),
        str(req["input_hash"]),
        str(req["policy_binding_hash"]),
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


class CorrelationRegistry:
    """Durable (tenant_id, run_id) correlation store with replay + tombstones."""

    def __init__(
        self,
        path: Path,
        capability_source: Optional[Callable[[str], bool]] = None,
        cancel_adapter: Optional[Callable[[str, str], Dict[str, Any]]] = None,
        default_lock_timeout: float = 10.0,
    ):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.capability_source = capability_source or (lambda executor: False)
        self.cancel_adapter = cancel_adapter
        self.default_lock_timeout = default_lock_timeout
        # in-process serialization complements the cross-process flock
        self._proc_lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._records: Dict[str, Dict[str, Any]] = {}
        self._load()
        # startup reconciliation: surface durable IDs before any new work
        states: Dict[str, int] = {}
        for rec in self._records.values():
            states[rec["state"]] = states.get(rec["state"], 0) + 1
        logger.info(
            "correlation registry open path=%s records=%d states=%s",
            self.path,
            len(self._records),
            states,
        )

    # ── storage ──

    def _load(self) -> None:
        if not self.path.exists():
            self._records = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._records = {k: v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError) as e:
            # fail visible: a corrupt durable store must not silently start empty
            raise CorrelationError(f"correlation store unreadable: {e}") from e

    def _save_locked(self, changed: Optional[Dict[str, Any]] = None) -> None:
        if changed is not None:
            self._records[f"{changed['tenant_id']}:{changed['run_id']}"] = changed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps(self._records, ensure_ascii=False, indent=2, sort_keys=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        dir_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _with_lock(self, fn: Callable[[], Any], lock_timeout: float) -> Any:
        acquired = self._proc_lock.acquire(timeout=lock_timeout)
        if not acquired:
            raise LockTimeout(f"correlation in-process lock busy after {lock_timeout}s")
        try:
            fh = open(self.lock_path, "w")
            try:
                deadline = time.monotonic() + lock_timeout
                while True:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as e:
                        if e.errno not in (errno.EACCES, errno.EAGAIN):
                            raise
                        if time.monotonic() >= deadline:
                            raise LockTimeout(f"correlation file lock busy after {lock_timeout}s") from e
                        time.sleep(0.01)
                # re-read durable state under the cross-process lock so a
                # sibling process's write is visible before any decision
                self._load()
                return fn()
            finally:
                try:
                    fcntl.flock(fh, fcntl.LOCK_UN)
                finally:
                    fh.close()
        finally:
            self._proc_lock.release()

    # ── public API ──

    def start(
        self,
        request: Dict[str, Any],
        launch: Optional[Callable[[Dict[str, Any]], str]] = None,
        lock_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        timeout = lock_timeout if lock_timeout is not None else self.default_lock_timeout
        for field in REQUIRED_START_FIELDS:
            if field not in request or request[field] in (None, ""):
                raise InvalidRequest(f"correlation start missing field: {field}")
        tenant = str(request["tenant_id"])
        run = str(request["run_id"])
        key = f"{tenant}:{run}"
        fingerprint = _input_fingerprint(request)

        def _decide() -> Dict[str, Any]:
            rec = self._records.get(key)
            if rec is not None:
                if rec.get("cancel_tombstone"):
                    # tombstone wins over everything, including input comparison
                    raise CancelledBeforeStart(f"correlation key {key} is cancelled")
                if rec.get("input_fingerprint") != fingerprint:
                    raise CorrelationConflict(f"correlation key {key} already exists with different input")
                state = rec.get("state")
                if state in (STATE_START_UNKNOWN, STATE_UNSUPPORTED, STATE_REGISTERED):
                    # response loss / unsupported / dispatch still in flight:
                    # no immediate retry — duplicate starts gate on lookup only
                    return {"state": STATE_START_UNKNOWN, "correlation": {"tenant_id": tenant, "run_id": run}}
                # started/terminal: replay the original run ref
                return {
                    "state": state,
                    "correlation": {"tenant_id": tenant, "run_id": run},
                    "executor": rec.get("executor", ""),
                    "executor_run_id": rec.get("executor_run_id", ""),
                }
            # new record: persist BEFORE any downstream execution
            rec = {
                "tenant_id": tenant,
                "run_id": run,
                "contract_version": request["contract_version"],
                "milestone_id": request["milestone_id"],
                "build_version": request["build_version"],
                "executor": request["executor"],
                "budget_reservation_id": request["budget_reservation_id"],
                "input_hash": request["input_hash"],
                "policy_binding_hash": request["policy_binding_hash"],
                "input_fingerprint": fingerprint,
                "state": STATE_REGISTERED,
                "executor_run_id": "",
                "terminal_state": "",
                "evidence_ref": "",
                "cancel_tombstone": False,
                "cancel_requested_at": "",
                "cancel_acknowledged": False,
                "cancel_terminal": False,
                "cancel_receipt": "",
                "final_cost_minor": 0,
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
            if not self.capability_source(str(request["executor"])):
                rec["state"] = STATE_UNSUPPORTED
                self._save_locked(rec)
                logger.warning(
                    "correlation start unsupported executor=%s tenant=%s run=%s",
                    request["executor"],
                    tenant,
                    run,
                )
                return {"state": STATE_UNSUPPORTED, "correlation": {"tenant_id": tenant, "run_id": run}}
            self._save_locked(rec)
            logger.info(
                "correlation start persisted tenant=%s run=%s executor=%s (pre-dispatch)",
                tenant,
                run,
                request["executor"],
            )
            if launch is not None:
                try:
                    executor_run_id = str(launch(request))
                except Exception as e:
                    rec["state"] = STATE_START_UNKNOWN
                    rec["updated_at"] = _now_iso()
                    self._save_locked(rec)
                    logger.error("correlation start outcome unknown tenant=%s run=%s: %s", tenant, run, e)
                    raise StartUnknown(f"correlation start outcome unknown for {key}; lookup only") from e
                rec["state"] = STATE_STARTED
                rec["executor_run_id"] = executor_run_id
                rec["updated_at"] = _now_iso()
                self._save_locked(rec)
            return {
                "state": rec["state"],
                "correlation": {"tenant_id": tenant, "run_id": run},
                "executor": rec["executor"],
                "executor_run_id": rec["executor_run_id"],
            }

        return self._with_lock(_decide, timeout)

    def mark_started(
        self, tenant_id: str, run_id: str, executor_run_id: str, lock_timeout: Optional[float] = None
    ) -> Dict[str, Any]:
        timeout = lock_timeout if lock_timeout is not None else self.default_lock_timeout
        key = f"{tenant_id}:{run_id}"

        def _apply() -> Dict[str, Any]:
            rec = self._records.get(key)
            if rec is None:
                raise InvalidRequest(f"correlation key not found: {key}")
            if rec.get("cancel_tombstone"):
                raise CancelledBeforeStart(f"correlation key {key} is cancelled")
            rec["state"] = STATE_STARTED
            rec["executor_run_id"] = executor_run_id
            rec["updated_at"] = _now_iso()
            self._save_locked(rec)
            return dict(rec)

        return self._with_lock(_apply, timeout)

    def mark_start_unknown(self, tenant_id: str, run_id: str, lock_timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = lock_timeout if lock_timeout is not None else self.default_lock_timeout
        key = f"{tenant_id}:{run_id}"

        def _apply() -> Dict[str, Any]:
            rec = self._records.get(key)
            if rec is None:
                raise InvalidRequest(f"correlation key not found: {key}")
            if rec.get("cancel_tombstone"):
                return dict(rec)
            rec["state"] = STATE_START_UNKNOWN
            rec["updated_at"] = _now_iso()
            self._save_locked(rec)
            return dict(rec)

        return self._with_lock(_apply, timeout)

    def lookup(self, tenant_id: str, run_id: str, lock_timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = lock_timeout if lock_timeout is not None else self.default_lock_timeout
        key = f"{tenant_id}:{run_id}"

        def _read() -> Dict[str, Any]:
            rec = self._records.get(key)
            if rec is None:
                return {
                    "correlation": {"tenant_id": tenant_id, "run_id": run_id},
                    "state": "absent",
                    "executor_run_id": "",
                    "terminal_state": "",
                    "evidence_ref": "",
                    "cancel_requested": False,
                    "final_cost_minor": 0,
                    "observed_at": _now_iso(),
                }
            return self._fact(rec)

        return self._with_lock(_read, timeout)

    def cancel(self, tenant_id: str, run_id: str, lock_timeout: Optional[float] = None) -> Dict[str, Any]:
        timeout = lock_timeout if lock_timeout is not None else self.default_lock_timeout
        key = f"{tenant_id}:{run_id}"

        def _apply() -> Dict[str, Any]:
            rec = self._records.get(key)
            if rec is None:
                # unknown executor never assumes cancelled: tombstone locally,
                # acknowledge nothing, no downstream cancel to issue yet
                rec = {
                    "tenant_id": tenant_id,
                    "run_id": run_id,
                    "state": STATE_REGISTERED,
                    "executor": "",
                    "executor_run_id": "",
                    "terminal_state": "",
                    "evidence_ref": "",
                    "cancel_tombstone": True,
                    "cancel_requested_at": _now_iso(),
                    "cancel_acknowledged": False,
                    "cancel_terminal": False,
                    "cancel_receipt": "",
                    "final_cost_minor": 0,
                    "created_at": _now_iso(),
                    "updated_at": _now_iso(),
                }
                self._save_locked(rec)
                logger.info("correlation cancel tombstoned (no record) tenant=%s run=%s", tenant_id, run_id)
                return self._cancel_fact(rec)
            if rec.get("cancel_tombstone"):
                # idempotent: tombstone already stands; downstream cancel was
                # issued at most once when the executor id was known
                return self._cancel_fact(rec)
            # tombstone FIRST, persist it, then cancel downstream
            rec["cancel_tombstone"] = True
            rec["cancel_requested_at"] = _now_iso()
            rec["state"] = STATE_CANCELLED
            rec["updated_at"] = _now_iso()
            self._save_locked(rec)
            logger.info("correlation cancel tombstoned tenant=%s run=%s", tenant_id, run_id)
            if rec.get("executor_run_id") and self.cancel_adapter is not None:
                try:
                    receipt = self.cancel_adapter(tenant_id, run_id)
                    rec["cancel_acknowledged"] = bool(receipt.get("ok", True))
                    rec["cancel_receipt"] = str(receipt.get("receipt", ""))
                except Exception as e:
                    # transport timeout / error is NOT a terminal verdict
                    rec["cancel_acknowledged"] = False
                    rec["cancel_receipt"] = ""
                    logger.error(
                        "correlation downstream cancel failed (tombstone stands) tenant=%s run=%s: %s",
                        tenant_id,
                        run_id,
                        e,
                    )
            else:
                logger.info("correlation cancel deferred (no executor run id) tenant=%s run=%s", tenant_id, run_id)
            self._save_locked(rec)
            return self._cancel_fact(rec)

        return self._with_lock(_apply, timeout)

    def mark_terminal(
        self,
        tenant_id: str,
        run_id: str,
        terminal_state: str,
        final_cost_minor: int = 0,
        evidence_ref: str = "",
        lock_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        timeout = lock_timeout if lock_timeout is not None else self.default_lock_timeout
        key = f"{tenant_id}:{run_id}"

        def _apply() -> Dict[str, Any]:
            rec = self._records.get(key)
            if rec is None:
                raise InvalidRequest(f"correlation key not found: {key}")
            rec["final_cost_minor"] = int(final_cost_minor)
            rec["terminal_state"] = str(terminal_state)
            if evidence_ref:
                rec["evidence_ref"] = str(evidence_ref)
            rec["updated_at"] = _now_iso()
            if rec.get("cancel_tombstone"):
                # late completion never resumes cancelled/disputed work: the
                # tombstone and cancelled state stand, only the cost is recorded
                rec["cancel_terminal"] = True
            else:
                rec["state"] = STATE_TERMINAL
            self._save_locked(rec)
            return self._fact(rec)

        return self._with_lock(_apply, timeout)

    def facts(self) -> Dict[str, Dict[str, Any]]:
        """Independent reader: unlocked snapshot of the durable store."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return {k: self._fact(v) for k, v in raw.items() if isinstance(v, dict)}

    def reconcile(self) -> List[Dict[str, Any]]:
        """Startup reconciliation: existing durable IDs before any new work."""
        return [
            {
                "tenant_id": rec.get("tenant_id", ""),
                "run_id": rec.get("run_id", ""),
                "state": rec.get("state", ""),
                "executor_run_id": rec.get("executor_run_id", ""),
                "cancel_tombstone": bool(rec.get("cancel_tombstone")),
            }
            for rec in self._records.values()
        ]

    # ── shapes ──

    def _fact(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "correlation": {"tenant_id": rec.get("tenant_id", ""), "run_id": rec.get("run_id", "")},
            "state": rec.get("state", ""),
            "executor": rec.get("executor", ""),
            "executor_run_id": rec.get("executor_run_id", ""),
            "terminal_state": rec.get("terminal_state", ""),
            "evidence_ref": rec.get("evidence_ref", ""),
            "cancel_requested": bool(rec.get("cancel_tombstone")),
            "cancel_acknowledged": bool(rec.get("cancel_acknowledged")),
            "cancel_tombstone": bool(rec.get("cancel_tombstone")),
            "final_cost_minor": int(rec.get("final_cost_minor", 0)),
            "observed_at": rec.get("updated_at", ""),
        }

    def _cancel_fact(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "correlation": {"tenant_id": rec.get("tenant_id", ""), "run_id": rec.get("run_id", "")},
            "requested": bool(rec.get("cancel_tombstone")),
            "acknowledged": bool(rec.get("cancel_acknowledged")),
            "terminal": bool(rec.get("cancel_terminal")) or rec.get("state") == STATE_TERMINAL,
            "tombstoned": bool(rec.get("cancel_tombstone")),
            "cancel_receipt": rec.get("cancel_receipt", ""),
            "final_cost_minor": int(rec.get("final_cost_minor", 0)),
            "evidence_ref": rec.get("evidence_ref", ""),
        }
