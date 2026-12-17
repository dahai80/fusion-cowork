"""Sync-safe last-resort cleanup for aiosqlite connections (issue #839).

A store that is garbage-collected after its owning event loop closed must
never let aiosqlite.Connection.__del__ create a Future on that loop — the
worker thread then dies with RuntimeError('Event loop is closed'). Store
classes call safe_close_sync from their own __del__ as a last resort;
deterministic close() remains the primary path.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from aiosqlite.core import _STOP_RUNNING_SENTINEL

logger = logging.getLogger(__name__)


def safe_close_sync(conn: Any) -> None:
    """Close an aiosqlite connection without touching any event loop.

    Stops the worker thread via a None-future stop sentinel (no Future is
    created, so no call_soon_threadsafe on a possibly-closed loop) and closes
    the raw sqlite3 handle inline. Idempotent: no-op when already closed.
    """
    if conn is None:
        return
    if getattr(conn, "_connection", None) is None and not getattr(conn, "_running", False):
        return
    try:
        raw = getattr(conn, "_connection", None)
        if raw is not None:
            try:
                raw.close()
            except sqlite3.Error:
                pass
            conn._connection = None
        conn._running = False
        conn._tx.put_nowait((None, lambda: _STOP_RUNNING_SENTINEL))
        thread = getattr(conn, "_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
    except Exception as exc:
        # __del__ context: never raise, never propagate into GC
        logger.debug("safe_close_sync best-effort cleanup failed: %s", exc)
