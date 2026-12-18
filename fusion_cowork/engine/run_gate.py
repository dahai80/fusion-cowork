"""Run-level concurrency gate (issue #461).

Keyed admission control for workflow runs: cap concurrent RUNNING runs per
concurrency_key so runs with distinct keys interleave (fair share) while
same-key runs queue FIFO. An optional global cap sits on top. Opt-in via env —
both caps unset/0 means no gating and zero behavior change.

issue #594: admission-time reservation — the slot is taken synchronously in
runs_start (try_reserve) so a same-key run is always `queued` when an earlier
same-key run has been admitted, even if that run's _execute has not reached
the gate yet. Slot accounting is plain counters (atomic on the single event
loop, no await between probe and reserve); queued runs wait via
acquire_reserved's poll loop.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 0.05


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(raw) if raw.strip() else default
    except ValueError:
        logger.warning(f"{name} invalid: {raw!r}, using {default}")
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    try:
        return float(raw) if raw.strip() else default
    except ValueError:
        logger.warning(f"{name} invalid: {raw!r}, using {default}")
        return default


class RunAdmissionRejected(RuntimeError):
    # issue #809: bounded pending queue — admission rejection carries a bounded
    # reason and a Retry-After hint for the HTTP surface (mapped to 429 there)
    def __init__(self, reason: str):
        super().__init__(f"run admission rejected: {reason}")
        self.reason = reason
        self.retry_after = 5


class RunGate:
    def __init__(
        self,
        max_running: int = 0,
        max_per_key: int = 0,
        max_pending: int = 0,
        max_pending_per_key: int = 0,
        pending_ttl: float = 0.0,
    ):
        self._max_running = max(0, int(max_running))
        self._max_per_key = max(0, int(max_per_key))
        # issue #809: bounded pending workload — caps on queued waiters, monotonic
        # queue deadlines, and explicit cleanup so overload can never exceed the
        # running + pending envelope (UMA safety)
        self._max_pending = max(0, int(max_pending))
        self._max_pending_per_key = max(0, int(max_pending_per_key))
        self._pending_ttl = max(0.0, float(pending_ttl))
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._pending_seq = 0
        self._global_running = 0
        self._key_running: Dict[str, int] = {}
        # issue #858: cap provenance — "static" (env default) or "calibrated"
        self._cap_source = "static"

    def apply_caps(self, max_running: int, max_pending: int, source: str = "calibrated") -> None:
        # issue #858: calibration path — a live gate can adopt budget-informed
        # caps when no static env override is present
        self._max_running = max(0, int(max_running))
        self._max_pending = max(0, int(max_pending))
        self._cap_source = str(source)
        logger.info(
            f"run gate caps applied: max_running={self._max_running} max_pending={self._max_pending} source={source}"
        )

    @classmethod
    def from_env(cls) -> RunGate:
        return cls(
            max_running=_int_env("FUSION_COWORK_MAX_RUNNING_RUNS", 0),
            max_per_key=_int_env("FUSION_COWORK_MAX_RUNNING_PER_KEY", 0),
            max_pending=_int_env("FUSION_COWORK_MAX_PENDING_RUNS", 0),
            max_pending_per_key=_int_env("FUSION_COWORK_MAX_PENDING_PER_KEY", 0),
            pending_ttl=_float_env("FUSION_COWORK_PENDING_TTL_SECONDS", 0.0),
        )

    @property
    def enabled(self) -> bool:
        return self._max_running > 0 or self._max_per_key > 0

    def saturated(self, key: str) -> bool:
        # pure synchronous probe — no await between this and try_reserve
        if self._max_running > 0 and self._global_running >= self._max_running:
            return True
        if self._max_per_key > 0 and self._key_running.get(key, 0) >= self._max_per_key:
            return True
        return False

    def try_reserve(self, key: str) -> bool:
        # issue #594: atomic admission-time reservation — True = slot held,
        # caller must eventually release(key). False = saturated or disabled.
        if not self.enabled or self.saturated(key):
            return False
        self._global_running += 1
        self._key_running[key] = self._key_running.get(key, 0) + 1
        return True

    async def acquire_reserved(self, key: str, ticket: str = "") -> None:
        # wait until a slot frees up, then reserve it (queued-run path);
        # disabled gate = unlimited slots, no-op.
        # issue #809: a pending ticket past its monotonic queue deadline raises
        # TimeoutError and cleans itself up — a queued run can never wait forever
        if not self.enabled:
            return
        try:
            while not self.try_reserve(key):
                if ticket and self._pending_expired(ticket):
                    self.cancel_pending(ticket)
                    raise TimeoutError(f"run gate pending deadline exceeded key={key}")
                await asyncio.sleep(_POLL_INTERVAL)
        finally:
            if ticket:
                # promoted (slot acquired) or expired-and-cleaned — either way the
                # pending entry must not leak
                self.promote_pending(ticket)

    async def acquire(self, key: str) -> None:
        # back-compat entry: reserve now or wait for a slot
        await self.acquire_reserved(key)

    def release(self, key: str) -> None:
        self._global_running = max(0, self._global_running - 1)
        self._key_running[key] = max(0, self._key_running.get(key, 0) - 1)
        logger.debug(f"run gate released key={key} running={dict(self._key_running)}")

    # ── issue #809: bounded pending admission ──────────────────────────────

    def _pending_expired(self, ticket: str) -> bool:
        entry = self._pending.get(ticket)
        if not entry:
            return False
        deadline = entry.get("deadline")
        return deadline is not None and time.monotonic() > deadline

    def admit_pending(self, key: str) -> Dict[str, Any]:
        if not self.enabled:
            return {"admitted": False, "reason": "gate_disabled"}
        if self._max_pending > 0 and len(self._pending) >= self._max_pending:
            return {"admitted": False, "reason": "global_pending_saturated"}
        if self._max_pending_per_key > 0 and self._pending_by_key().get(key, 0) >= self._max_pending_per_key:
            return {"admitted": False, "reason": "key_pending_saturated"}
        self._pending_seq += 1
        ticket = f"pg-{self._pending_seq}"
        deadline = (time.monotonic() + self._pending_ttl) if self._pending_ttl > 0 else None
        self._pending[ticket] = {"key": key, "deadline": deadline}
        return {"admitted": True, "ticket": ticket, "deadline": deadline}

    def promote_pending(self, ticket: str) -> None:
        self._pending.pop(ticket, None)

    def cancel_pending(self, ticket: str) -> None:
        self._pending.pop(ticket, None)

    def _pending_by_key(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for entry in self._pending.values():
            k = str(entry.get("key") or "default")
            counts[k] = counts.get(k, 0) + 1
        return counts

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "max_running": self._max_running,
            "max_per_key": self._max_per_key,
            "max_pending": self._max_pending,
            "max_pending_per_key": self._max_pending_per_key,
            "pending_ttl": self._pending_ttl,
            "cap_source": self._cap_source,
            "running_by_key": dict(self._key_running),
            "pending_by_key": self._pending_by_key(),
        }
