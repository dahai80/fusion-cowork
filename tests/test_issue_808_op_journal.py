# issue #808: durable operation journal + idempotent side-effect ledger for the
# FactoryLineRunner — stable operation keys, STEP_INTENT/STEP_COMPLETED journaling,
# replay dedup, visible duplicate-key failure, version-gated recovery.

from __future__ import annotations

import pytest

from fusion_cowork.factory.config import FactoryLineConfig
from fusion_cowork.factory.op_journal import (
    JOURNAL_VERSION,
    DuplicateOperationKey,
    OpJournal,
    RecoveryRequired,
    operation_key,
)
from fusion_cowork.factory.runner import LINE_DONE, FactoryLineRunner


@pytest.fixture
async def journal(tmp_path):
    j = OpJournal(str(tmp_path / "ops.db"))
    await j.connect()
    yield j
    await j.close()


async def test_intent_completed_roundtrip(journal):
    key = operation_key("SO-1", "build", "build")
    entry = await journal.record_intent("SO-1", "build", "build", {"input": "x"})
    assert entry["replay"] is False
    assert entry["operation_key"] == key
    await journal.record_completed(key, {"ok": True, "detail": {"n": 1}}, ctx_delta={"build_done": True})
    done = await journal.completed_result(key)
    assert done["result"] == {"ok": True, "detail": {"n": 1}}
    assert done["ctx_delta"] == {"build_done": True}


async def test_replayed_completed_key_returns_recorded_result(journal):
    key = operation_key("SO-2", "deliver", "deliver")
    await journal.record_intent("SO-2", "deliver", "deliver", {"p": 1})
    await journal.record_completed(key, {"ok": True}, ctx_delta={"delivered": "y"})
    again = await journal.record_intent("SO-2", "deliver", "deliver", {"p": 1})
    assert again["replay"] is True
    assert again["result"] == {"ok": True}
    assert again["ctx_delta"] == {"delivered": "y"}


async def test_same_key_different_payload_fails_visibly(journal):
    await journal.record_intent("SO-3", "build", "build", {"input": "a"})
    with pytest.raises(DuplicateOperationKey):
        await journal.record_intent("SO-3", "build", "build", {"input": "b"})


async def test_intent_only_replay_is_not_completed(journal):
    await journal.record_intent("SO-4", "build", "build", {"input": "a"})
    # transport retry keeps the key — no duplicate failure, still not completed
    again = await journal.record_intent("SO-4", "build", "build", {"input": "a"})
    assert again["replay"] is False
    assert await journal.completed_result(operation_key("SO-4", "build", "build")) is None


async def test_event_seq_unique_and_monotonic_per_order(journal):
    e1 = await journal.record_intent("SO-5", "build", "build", {})
    e2 = await journal.record_intent("SO-5", "verify", "verify", {})
    e3 = await journal.record_intent("SO-6", "build", "build", {})
    assert e1["event_seq"] == 1
    assert e2["event_seq"] == 2
    assert e3["event_seq"] == 1


async def test_version_mismatch_raises_recovery_required(tmp_path):
    path = str(tmp_path / "ops.db")
    j1 = OpJournal(path, journal_version=JOURNAL_VERSION)
    await j1.connect()
    await j1.record_intent("SO-7", "build", "build", {})
    await j1.close()
    j2 = OpJournal(path, journal_version=JOURNAL_VERSION + 1)
    with pytest.raises(RecoveryRequired):
        await j2.connect()


async def test_replay_projection_deterministic(journal):
    k1 = operation_key("SO-8", "build", "build")
    k2 = operation_key("SO-8", "verify", "verify")
    await journal.record_intent("SO-8", "build", "build", {})
    await journal.record_intent("SO-8", "verify", "verify", {})
    await journal.record_completed(k1, {"ok": True}, ctx_delta={"a": 1})
    await journal.record_completed(k2, {"ok": True}, ctx_delta={"b": 2})
    proj = await journal.replay_projection("SO-8")
    assert [(row["station"], row["logical_step_id"]) for row in proj] == [("build", "build"), ("verify", "verify")]
    assert proj[0]["result"] == {"ok": True}


def _make_config():
    return FactoryLineConfig(
        {
            "schema_version": "1.0.0",
            "repo": "dahai80/fusion-cli",
            "memory_lease": {"socket_path": "/tmp/nonexistent-sv.sock", "memory_budget_mb": 8192, "ttl_ms": 30000},
            "verification": {"commands": [{"name": "true_check", "cmd": "true"}]},
        }
    )


def _ctx(order_no: str) -> dict:
    return {
        "order_no": order_no,
        "trace_id": f"t-{order_no}",
        "issue_ref": "r#1",
        "issue_number": 1,
        "issue_body": "do it",
        "task_type": "bugfix",
        "base_commit": "abc",
    }


def _make_runner(journal, executor):
    return FactoryLineRunner(config=_make_config(), order_store=None, station_executor=executor, op_journal=journal)


@pytest.mark.asyncio
async def test_runner_journals_intent_and_completed_per_station(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = {"n": 0}

    async def executor(station: str, ctx: dict) -> dict:
        calls["n"] += 1
        ctx[f"{station}_done"] = True
        return {"ok": True, "detail": {"station": station}}

    j = OpJournal(str(tmp_path / "ops.db"))
    await j.connect()
    runner = _make_runner(j, executor)
    out = await runner.run(_ctx("SO-9"))
    assert out["line_state"] == LINE_DONE
    proj = await j.replay_projection("SO-9")
    assert len(proj) > 0
    # completed count matches projection; no orphan STEP_INTENT rows remain
    # (intent converts to completed in place on the same row)
    assert await j.count_events("SO-9", "STEP_COMPLETED") == len(proj)
    assert await j.count_events("SO-9", "STEP_INTENT") == 0
    await j.close()


@pytest.mark.asyncio
async def test_runner_replay_skips_completed_stations_zero_duplicate_effects(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = {"n": 0}

    async def executor(station: str, ctx: dict) -> dict:
        calls["n"] += 1
        ctx[f"{station}_done"] = True
        return {"ok": True, "detail": {"station": station}}

    j = OpJournal(str(tmp_path / "ops.db"))
    await j.connect()
    ctx = _ctx("SO-10")
    runner = _make_runner(j, executor)
    await runner.run(dict(ctx))
    first = calls["n"]
    out2 = await runner.run(dict(ctx))
    assert out2["line_state"] == LINE_DONE
    assert calls["n"] == first
    await j.close()


@pytest.mark.asyncio
async def test_runner_duplicate_key_different_payload_fails_line(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))

    async def executor(station: str, ctx: dict) -> dict:
        ctx[f"{station}_done"] = True
        return {"ok": True, "detail": {"station": station}}

    j = OpJournal(str(tmp_path / "ops.db"))
    await j.connect()
    runner = _make_runner(j, executor)
    await runner.run(_ctx("SO-11"))
    out = await runner.run({**_ctx("SO-11"), "changed": "payload"})
    assert out["line_state"] == "failed"
    assert "duplicate_operation_key" in str(out.get("detail", {}).get("error", ""))
    await j.close()


@pytest.mark.asyncio
async def test_runner_without_journal_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = {"n": 0}

    async def executor(station: str, ctx: dict) -> dict:
        calls["n"] += 1
        return {"ok": True, "detail": {"station": station}}

    runner = FactoryLineRunner(config=_make_config(), order_store=None, station_executor=executor)
    out = await runner.run(_ctx("SO-12"))
    assert out["line_state"] == LINE_DONE
    assert calls["n"] > 0
