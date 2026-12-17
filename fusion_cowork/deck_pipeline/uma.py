# issue #830: UMA stagger — arbitrate unified-memory pressure between the
# soffice render pool and the VLM before RENDERING_PREVIEW hands off to
# VISUAL_REVIEW. Opt-in via FUSION_COWORK_UMA_STAGGER=1: fusion-mlx does not
# expose a vlm_ready preload ack yet (gateway role routing is a parallel
# issue), so the full gate is staged behind the flag; when off, the FSM is
# unchanged. Free-memory probe degrades to "unconstrained" when psutil is
# unavailable so the gate can never block on a missing probe.
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import time
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_VLM_MIN_FREE_BYTES = 6 * 1024**3
DEFAULT_SOFFICE_EXIT_TIMEOUT = 30.0
DEFAULT_SOFFICE_POLL_INTERVAL = 0.5

_OFF_VALUES = {"0", "false", "off", "no"}


def enabled() -> bool:
    raw = os.environ.get("FUSION_COWORK_UMA_STAGGER", "").strip().lower()
    return bool(raw) and raw not in _OFF_VALUES


def min_free_bytes() -> int:
    raw = os.environ.get("FUSION_COWORK_VLM_MIN_FREE_BYTES", "").strip()
    if not raw:
        return DEFAULT_VLM_MIN_FREE_BYTES
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("invalid FUSION_COWORK_VLM_MIN_FREE_BYTES=%r, using default", raw)
        return DEFAULT_VLM_MIN_FREE_BYTES


def soffice_running() -> bool:
    if shutil.which("pgrep") is None:
        return False
    try:
        out = subprocess.run(["pgrep", "-f", "soffice"], capture_output=True, timeout=5)
        return out.returncode == 0
    except Exception as exc:
        logger.debug("soffice probe failed: %s", exc)
        return False


def host_free_bytes() -> int:
    try:
        import psutil

        return int(psutil.virtual_memory().available)
    except Exception:
        # probe unavailable: treat as unconstrained — never block on a missing probe
        return 1 << 62


async def wait_soffice_exit(
    timeout: float = DEFAULT_SOFFICE_EXIT_TIMEOUT, poll: float = DEFAULT_SOFFICE_POLL_INTERVAL
) -> bool:
    deadline = time.monotonic() + timeout
    while soffice_running():
        if time.monotonic() >= deadline:
            logger.warning("uma.soffice_exit_timeout: soffice still running after %.0fs", timeout)
            return False
        await asyncio.sleep(poll)
    return True


async def vlm_window_ready(
    timeout: float = DEFAULT_SOFFICE_EXIT_TIMEOUT, poll: float = DEFAULT_SOFFICE_POLL_INTERVAL
) -> bool:
    if not await wait_soffice_exit(timeout=timeout, poll=poll):
        return False
    free = host_free_bytes()
    floor = min_free_bytes()
    if free < floor:
        logger.warning("uma.memory_floor_miss: free=%d floor=%d", free, floor)
        return False
    return True


class MemoryLease:
    # acquire = soffice exit + free-memory floor confirmed; release = weights
    # may be evicted, emit uma_cycle telemetry for the run.
    def __init__(self, job_id: str = "", timeout: float = DEFAULT_SOFFICE_EXIT_TIMEOUT):
        self.job_id = job_id
        self.timeout = timeout
        self.acquired = False
        self.waited_ms = 0
        self._start = 0.0

    async def __aenter__(self) -> MemoryLease:
        self._start = time.monotonic()
        self.acquired = await vlm_window_ready(timeout=self.timeout)
        self.waited_ms = int((time.monotonic() - self._start) * 1000)
        if not self.acquired:
            raise MemoryPressureError(f"job={self.job_id} vlm window not available (waited_ms={self.waited_ms})")
        logger.info("uma.lease_acquired job=%s waited_ms=%d free=%d", self.job_id, self.waited_ms, host_free_bytes())
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        elapsed_ms = int((time.monotonic() - self._start) * 1000)
        logger.info(
            "uma_cycle job=%s vlm_window_ms=%d acquired=%s outcome=%s",
            self.job_id,
            elapsed_ms,
            self.acquired,
            "ok" if exc_type is None else type(exc).__name__,
        )

    def telemetry(self) -> dict[str, Any]:
        return {"event": "uma_cycle", "job_id": self.job_id, "vlm_window_ms": self.waited_ms, "acquired": self.acquired}


class MemoryPressureError(RuntimeError):
    pass
