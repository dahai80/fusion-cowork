# issue #907: observable cascading cancellation. Spawning nodes register their
# subprocesses here; engine.cancel() escalates from the cooperative cancel
# flag to SIGTERM (process group when available) and, after a bounded grace
# window, SIGKILL — so cancelled runs never orphan renderer or trainer
# children. Registration is best-effort: a node that never registers keeps
# pure cooperative semantics.

from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import Any

logger = logging.getLogger(__name__)

_GRACE_SECONDS = 8.0

# execution_id -> {name_or_key: process-like object}
_processes: dict[str, dict[str, Any]] = {}


def register(execution_id: str, key: str, proc: Any) -> None:
    if not execution_id:
        return
    _processes.setdefault(execution_id, {})[key] = proc
    logger.debug(f"proc registered: exec={execution_id} key={key} pid={getattr(proc, 'pid', None)}")


def unregister(execution_id: str, key: str) -> None:
    procs = _processes.get(execution_id)
    if procs is not None:
        procs.pop(key, None)
        if not procs:
            _processes.pop(execution_id, None)


def registered(execution_id: str) -> list[str]:
    return list(_processes.get(execution_id, {}))


def _signal_process_group(proc: Any, sig: int) -> bool:
    pid = getattr(proc, "pid", None)
    if pid is None:
        return False
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


async def terminate_all(execution_id: str, grace_seconds: float = _GRACE_SECONDS) -> dict[str, str]:
    """Terminate every process registered for a run. Returns per-key outcomes:
    terminated / already_exited / escalate_killed / signal_failed."""
    procs = _processes.pop(execution_id, {})
    outcomes: dict[str, str] = {}
    if not procs:
        return outcomes
    logger.info(f"cancel escalation: exec={execution_id} procs={len(procs)} grace={grace_seconds}s")
    for key, proc in procs.items():
        try:
            if proc.returncode is not None:
                outcomes[key] = "already_exited"
                continue
            if not _signal_process_group(proc, signal.SIGTERM):
                proc.terminate()
            outcomes[key] = "terminated"
        except Exception as exc:
            logger.warning(f"cancel SIGTERM failed: exec={execution_id} key={key} error={exc}")
            outcomes[key] = "signal_failed"
    survivors = [(k, p) for k, p in procs.items() if outcomes.get(k) == "terminated"]
    if survivors:
        try:
            await asyncio.wait_for(
                asyncio.gather(*[_wait_exit(p) for _, p in survivors]), timeout=grace_seconds
            )
        except asyncio.TimeoutError:
            for key, proc in survivors:
                try:
                    if proc.returncode is None:
                        if not _signal_process_group(proc, signal.SIGKILL):
                            proc.kill()
                        outcomes[key] = "escalate_killed"
                        logger.warning(f"cancel SIGKILL escalation: exec={execution_id} key={key}")
                except Exception as exc:
                    logger.warning(f"cancel SIGKILL failed: exec={execution_id} key={key} error={exc}")
                    outcomes[key] = "signal_failed"
    return outcomes


async def _wait_exit(proc: Any) -> None:
    try:
        await proc.wait()
    except Exception:
        pass
