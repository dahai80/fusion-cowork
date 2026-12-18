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
import threading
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


def test_hygiene_close_skips_connection_with_dead_worker_thread(tmp_path):
    from tests import conftest

    def run_and_leak():
        async def make():
            return await aiosqlite.connect(str(tmp_path / "deadworker.db"))

        return asyncio.run(make())

    conn = run_and_leak()
    assert conn._connection is not None, "test setup failed to leak a connection"
    dead_thread = threading.Thread(target=lambda: None, name="aiosqlite-dead-sim")
    dead_thread.start()
    dead_thread.join()
    conn._thread = dead_thread
    closed = asyncio.run(conftest._hygiene_close(conn))
    assert closed is False, "hygiene close must not attempt a dead-worker connection"
    assert conn._connection is not None, "dead-worker connection handle was mutated"


def test_hygiene_close_closes_connection_with_live_worker(tmp_path):
    from tests import conftest

    def run_and_leak():
        async def make():
            return await aiosqlite.connect(str(tmp_path / "liveworker.db"))

        return asyncio.run(make())

    conn = run_and_leak()
    assert conn._connection is not None, "test setup failed to leak a connection"
    closed = asyncio.run(conftest._hygiene_close(conn))
    assert closed is True, "hygiene close failed on a connection with a live worker"
    assert conn._connection is None, "live-worker connection was not closed"


def test_worker_delivery_to_dead_loop_does_not_raise_thread_exception(tmp_path):

    import aiosqlite.core

    hook_calls = []
    original_hook = threading.excepthook

    def _recording_hook(args):
        hook_calls.append(args)

    threading.excepthook = _recording_hook
    try:
        holder = []

        def run_and_leak():
            async def make():
                conn = await aiosqlite.connect(str(tmp_path / "stale.db"))
                holder.append(asyncio.get_running_loop().create_future())
                return conn

            return asyncio.run(make())

        conn = run_and_leak()
        assert conn is not None and conn._connection is not None, "test setup failed to leak a connection"
        conn._tx.put_nowait((holder[0], lambda: "stale-op"))
        conn._thread.join(timeout=5.0)
        assert not hook_calls, (
            "aiosqlite worker crashed delivering to a dead loop: "
            f"{hook_calls[0].exc_type.__name__}: {hook_calls[0].exc_value}"
        )
    finally:
        threading.excepthook = original_hook
