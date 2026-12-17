# issue #839: aiosqlite connections abandoned by a test get GC'd after their owning
# event loop is already closed; Connection.__del__/the worker thread then crash with
# 'RuntimeError: Event loop is closed' and CI shows ##[error] annotations even on
# green runs (39 annotations across the PR #825 Ubuntu shards). The suite-wide
# hygiene finalizer in tests/conftest.py must close every leaked connection at
# teardown (whose owning loop is dead) before its dead loop can hurt, and must
# leave connections owned by still-running loops to their owners.

from __future__ import annotations

import asyncio
import gc
import weakref

import aiosqlite


def test_leaked_connection_closed_by_hygiene_finalizer(tmp_path):
    from tests import conftest

    opened = []

    def run_and_leak():
        async def make():
            return await aiosqlite.connect(str(tmp_path / "leak.db"))

        conn = asyncio.run(make())
        opened.append(conn)

    run_and_leak()
    gc.collect()
    assert opened, "test setup failed to open a connection"
    assert opened[0]._connection is not None, "test setup failed to leak a connection"
    closed = conftest._hygiene_sweep()
    assert closed == 1, "hygiene sweep did not account for the leaked connection"
    assert opened[0]._connection is None, "connection leaked past sweep; hygiene finalizer did not close it"


def test_closed_connection_untouched_by_hygiene_finalizer(tmp_path):
    opened = []

    def run_and_close():
        async def go():
            conn = await aiosqlite.connect(str(tmp_path / "closed.db"))
            await conn.close()
            opened.append(conn)

        asyncio.run(go())

    run_and_close()
    gc.collect()
    assert opened[0]._connection is None


class _FakeConn:
    def __init__(self, handle):
        self._connection = handle


def test_survivor_decision_skips_alive_loop_and_closed_conns():
    from tests import conftest

    conn = _FakeConn(object())
    conn_closed = _FakeConn(None)
    alive_loop = asyncio.new_event_loop()
    dead_loop = asyncio.new_event_loop()
    try:
        dead_loop.close()
        tracked_alive = [(weakref.ref(conn), alive_loop)]
        tracked_dead = [(weakref.ref(conn), dead_loop)]
        tracked_unbound = [(weakref.ref(conn), None)]
        tracked_already_closed = [(weakref.ref(conn_closed), dead_loop)]
        assert conftest._aiosqlite_survivors(tracked_alive) == []
        assert conftest._aiosqlite_survivors(tracked_dead) == [conn]
        assert conftest._aiosqlite_survivors(tracked_unbound) == [conn]
        assert conftest._aiosqlite_survivors(tracked_already_closed) == []
    finally:
        alive_loop.close()
