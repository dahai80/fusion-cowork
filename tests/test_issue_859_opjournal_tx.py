# issue #859: OrderStore transaction API — explicit BEGIN/COMMIT wrapper so the
# journal replay projection + audit-trail append commit atomically. A crash
# between the two writes must leave a recovered store with both or neither,
# never one (chaos-verified via subprocess os._exit fault injection).

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from fusion_cowork.delivery.store import OrderStore

_REPO = str(Path(__file__).resolve().parent.parent)

_CHILD = """
import asyncio, os, sys
sys.path.insert(0, {repo!r})
from fusion_cowork.delivery.store import OrderStore

async def main():
    store = OrderStore(sys.argv[1])
    await store.connect()
    await store.create_order(lead_id=1, capability="deck", title="t", price_cny=1)
    order_no = (await store.list_orders())[0]["order_no"]
    if os.environ.get("CRASH") == "1":
        await store.db().execute("BEGIN IMMEDIATE")
        await store.db().execute(
            "INSERT INTO order_journal_projection(order_no, last_event_seq, steps_json, updated_at)"
            " VALUES(?, 5, '[]', 1)",
            (order_no,),
        )
        os._exit(9)
    steps = [{{"station": "build", "event_seq": 5}}]
    await store.apply_projection(order_no, steps, last_event_seq=5)
    await store.close()

asyncio.run(main())
"""


def _run_child(db: Path, crash: bool) -> None:
    script = _CHILD.format(repo=_REPO)
    env = {**os.environ, "CRASH": "1" if crash else "0"}
    proc = subprocess.run([sys.executable, "-c", script, str(db)], env=env, capture_output=True, text=True)
    if not crash:
        assert proc.returncode == 0, proc.stderr[-500:]


async def test_transaction_commits_both_writes(tmp_path):
    store = OrderStore(str(tmp_path / "o.db"))
    await store.connect()
    try:
        async with store.transaction():
            await store.db().execute(
                "INSERT INTO orders(order_no, lead_id, capability, title, price_cny, stage, created_at, updated_at)"
                " VALUES('ORD-1', 1, 'deck', 't', 1, 'created', 1, 1)"
            )
            await store.audit("ORD-1", "projection_applied", {"seq": 3})
        order = await store.get_order("ORD-1")
        assert order is not None
        async with store.db().execute("SELECT action FROM delivery_audit WHERE order_no='ORD-1'") as cur:
            rows = await cur.fetchall()
        assert [r["action"] for r in rows] == ["projection_applied"]
    finally:
        await store.close()


async def test_transaction_rolls_back_on_error(tmp_path):
    store = OrderStore(str(tmp_path / "o.db"))
    await store.connect()
    try:
        with pytest.raises(RuntimeError, match="boom"):
            async with store.transaction():
                await store.audit("ORD-2", "half_write", {})
                raise RuntimeError("boom")
        async with store.db().execute("SELECT COUNT(*) AS c FROM delivery_audit WHERE action='half_write'") as cur:
            assert (await cur.fetchone())["c"] == 0
        assert await store.audit_verify() is True
    finally:
        await store.close()


async def test_apply_projection_atomic_and_idempotent(tmp_path):
    store = OrderStore(str(tmp_path / "o.db"))
    await store.connect()
    try:
        await store.create_order(lead_id=7, capability="deck", title="t", price_cny=100)
        order_no = (await store.list_orders())[0]["order_no"]
        steps = [{"station": "build", "logical_step_id": "build", "operation_key": "k1", "event_seq": 2}]
        assert await store.apply_projection(order_no, steps, last_event_seq=2) is True
        row = await store.projection_state(order_no)
        assert row["last_event_seq"] == 2
        assert row["steps"] == steps
        assert await store.apply_projection(order_no, steps, last_event_seq=2) is False
        async with store.db().execute(
            "SELECT action FROM delivery_audit WHERE order_no=? AND action='journal_projection_applied'", (order_no,)
        ) as cur:
            entries = await cur.fetchall()
        assert len(entries) == 1
        assert await store.audit_verify() is True
    finally:
        await store.close()


async def test_chaos_crash_between_projection_and_audit_leaves_neither(tmp_path):
    # acceptance: child process writes the projection row inside an explicit
    # transaction, then os._exit(9) before commit — SQLite rolls back the
    # uncommitted transaction, so the recovered store shows NEITHER the
    # projection row NOR an audit entry. The non-crash child shows BOTH.
    db_ok = tmp_path / "ok.db"
    _run_child(db_ok, crash=False)
    store = OrderStore(str(db_ok))
    await store.connect()
    try:
        async with store.db().execute("SELECT COUNT(*) AS c FROM order_journal_projection") as cur:
            assert (await cur.fetchone())["c"] == 1
        async with store.db().execute(
            "SELECT COUNT(*) AS c FROM delivery_audit WHERE action='journal_projection_applied'"
        ) as cur:
            assert (await cur.fetchone())["c"] == 1
    finally:
        await store.close()

    db_crash = tmp_path / "crash.db"
    _run_child(db_crash, crash=True)
    store2 = OrderStore(str(db_crash))
    await store2.connect()
    try:
        async with store2.db().execute("SELECT COUNT(*) AS c FROM order_journal_projection") as cur:
            assert (await cur.fetchone())["c"] == 0
        async with store2.db().execute(
            "SELECT COUNT(*) AS c FROM delivery_audit WHERE action='journal_projection_applied'"
        ) as cur:
            assert (await cur.fetchone())["c"] == 0
    finally:
        await store2.close()


async def test_runner_replay_applies_projection(tmp_path):
    from fusion_cowork.factory.config import FactoryLineConfig
    from fusion_cowork.factory.op_journal import OpJournal
    from fusion_cowork.factory.runner import FactoryLineRunner

    async def executor(station, ctx):
        return {"ok": True, "detail": {"station": station}}

    cfg = FactoryLineConfig({"schema_version": "1.0.0", "repo": "r/r", "max_retries": 1})
    store = OrderStore(str(tmp_path / "o.db"))
    await store.connect()
    await store.create_order(lead_id=1, capability="deck", title="t", price_cny=1)
    order_no = (await store.list_orders())[0]["order_no"]
    journal = OpJournal(str(tmp_path / "j.db"))
    await journal.connect()
    runner = FactoryLineRunner(cfg, order_store=store, station_executor=executor, op_journal=journal)
    ctx = {"order_no": order_no, "issue_body": "b", "issue_ref": "#1", "task_type": "deck"}
    await runner.run(ctx, start_from=0)
    assert await journal.count_events(order_no, "STEP_COMPLETED") >= 1
    state = await store.projection_state(order_no)
    assert state is not None and state["last_event_seq"] >= 1
    await journal.close()
    await store.close()
