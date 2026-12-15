"""Node-level interrupt primitive — LangGraph-style human-in-the-loop value injection.

A node executor calls ``interrupt(key, payload)`` mid-execution:
- first pass (no resume value yet): raises InterruptError, the engine parks the run
- after ``resolve_interrupt(exec_id, key, value)`` (or an interrupt_resume directive):
  the node re-executes from the top and interrupt() returns the injected value

Contract: node executors must be side-effect-safe on re-execution — everything
before the interrupt() call runs again on resume (same contract as LangGraph
interrupt()). The resume value travels through the run redirection directive
channel, so it is persisted with the run record and replayed on recovery.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class InterruptError(Exception):
    # raised by interrupt() on the first pass; the engine catches it and parks the run
    def __init__(self, key: str = "", payload: Optional[Dict[str, Any]] = None):
        super().__init__(key or "interrupt")
        self.key = key
        self.payload = dict(payload or {})


class InterruptState:
    # per-node-execution view onto the engine's resume-value store (set by _run_node);
    # consumed tracks keys read during this execution — the engine clears them when
    # the node succeeds, so a later node interrupting the same key parks again
    __slots__ = ("consumed", "exec_id", "node_id", "store")

    def __init__(self, exec_id: str, node_id: str, store: Dict[str, Dict[str, Any]]):
        self.exec_id = exec_id
        self.node_id = node_id
        self.store = store
        self.consumed: set = set()


_current_state: ContextVar[Optional[InterruptState]] = ContextVar("fc_interrupt_state", default=None)


def interrupt(key: str = "", payload: Optional[Dict[str, Any]] = None) -> Any:
    # sync on purpose: park (raise) or return the injected resume value.
    # Values are NOT popped on read: a node with several interrupts re-executes
    # from the top after each resolve, and earlier answers must stay readable
    # (LangGraph replays prior interrupt results the same way). The engine
    # clears consumed keys once the node succeeds.
    state = _current_state.get()
    if state is None:
        raise RuntimeError("interrupt() called outside engine node execution")
    resumes = state.store.get(state.exec_id)
    if resumes and key in resumes:
        state.consumed.add(key)
        logger.info(f"interrupt value injected: exec={state.exec_id} node={state.node_id} key={key}")
        return resumes[key]
    logger.info(f"interrupt requested: exec={state.exec_id} node={state.node_id} key={key}")
    raise InterruptError(key, payload)
