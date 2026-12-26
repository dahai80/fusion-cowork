"""Issue #794: FactoryLineRunner + factory_line.yaml + lease-bound order state machine + quoting engine."""

import json
import os
from pathlib import Path

import pytest

from fusion_cowork.delivery.store import OrderStore
from fusion_cowork.factory.config import FactoryLineConfig, FactoryLineConfigError, load_factory_line
from fusion_cowork.factory.lease import ACQUIRE_DENIED, ACQUIRE_GRANTED, LocalLeaseBackend, make_lease_backend
from fusion_cowork.factory.quoting import quote_order
from fusion_cowork.factory.runner import (
    LINE_DONE,
    LINE_FAILED,
    LINE_PAUSED_BY_LEASE,
    FactoryLineRunner,
)
from fusion_cowork.factory.trace import TraceRecordBuilder, new_trace_id, persist_trace, spec_hash

_EXAMPLE = Path(__file__).resolve().parents[1] / "fusion_cowork" / "factory" / "factory_line.example.yaml"


@pytest.fixture
async def store(tmp_path):
    s = OrderStore(str(tmp_path / "delivery.db"))
    await s.connect()
    order = await s.create_order(lead_id=794, capability="factory", title="factory line order", price_cny=5000)
    yield s, order
    await s.close()


def _cfg(**overrides) -> FactoryLineConfig:
    data = {
        "schema_version": "1.0.0",
        "repo": "dahai80/fusion-cli",
        "memory_lease": {"socket_path": "/tmp/nonexistent-sv.sock", "memory_budget_mb": 8192, "ttl_ms": 30000},
        "verification": {"commands": [{"name": "true_check", "cmd": "true"}]},
    }
    data.update(overrides)
    return FactoryLineConfig(data)


# ── config ──


def test_example_yaml_loads():
    cfg = load_factory_line(str(_EXAMPLE))
    assert cfg.repo == "dahai80/fusion-cli"
    assert cfg.lease["memory_budget_mb"] == 8192
    assert len(cfg.verify_commands) == 3
    assert cfg.max_retries == 3


def test_missing_repo_rejected():
    with pytest.raises(FactoryLineConfigError) as e:
        FactoryLineConfig({"schema_version": "1.0.0"})
    assert "repo" in str(e.value)


def test_bad_schema_version_rejected():
    with pytest.raises(FactoryLineConfigError) as e:
        FactoryLineConfig({"schema_version": "9.9.9", "repo": "r/x"})
    assert "schema_version" in str(e.value)


def test_bad_verify_command_rejected():
    with pytest.raises(FactoryLineConfigError) as e:
        _cfg(verification={"commands": [{"name": "x"}]})
    assert "name and cmd" in str(e.value)


def test_missing_file_readable_error():
    with pytest.raises(FactoryLineConfigError) as e:
        load_factory_line("/nonexistent/factory_line.yaml")
    assert "not found" in str(e.value)


# ── trace record ──


def _builder_kwargs():
    return (
        {
            "repo": "dahai80/fusion-cli",
            "base_commit": "abc123",
            "issue_ref": "fusion-cli#1",
            "task_type": "bugfix",
            "spec_hash": spec_hash("body"),
        },
        {"harness_version": "t", "model_id": "m", "adapter_id": "a", "canary_group": "", "lease_id": "factory:x"},
    )


def test_trace_record_full_required_set():
    task, runtime = _builder_kwargs()
    b = TraceRecordBuilder(new_trace_id(), "repo:issue-1", task, runtime)
    assert b.validate() == []
    rec = json.loads(b.to_jsonl_line())
    for k in (
        "schema_version",
        "trace_id",
        "space_id",
        "task",
        "runtime",
        "steps",
        "token_metrics",
        "verification",
        "human_feedback",
        "training_eligibility",
    ):
        assert k in rec


def test_trace_missing_lease_rejected():
    task, runtime = _builder_kwargs()
    runtime["lease_id"] = ""
    with pytest.raises(ValueError) as e:
        TraceRecordBuilder(new_trace_id(), "s", task, runtime)
    assert "lease_id" in str(e.value)


def test_trace_persist_and_quarantine(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    task, runtime = _builder_kwargs()
    b = TraceRecordBuilder(new_trace_id(), "repo:issue-2", task, runtime)
    path = persist_trace(b)
    assert path.is_file()
    assert json.loads(path.read_text().splitlines()[0])["trace_id"] == b.record["trace_id"]
    b2 = TraceRecordBuilder(new_trace_id(), "repo:issue-3", task, runtime)
    persist_trace(b2, desensitized=False)
    assert b2.record["training_eligibility"]["quarantined"] is True


def test_spec_hash_deterministic():
    assert spec_hash("abc") == spec_hash("abc") and spec_hash("abc") != spec_hash("abd")


# ── lease ──


async def test_local_lease_acquire_revoke_pause():
    backend = LocalLeaseBackend(memory_budget_mb=100)
    grant = await backend.acquire("l1", {"memory_budget_mb": 50, "ttl_ms": 1000})
    assert grant["status"] == ACQUIRE_GRANTED
    await backend.revoke("l1")
    state = await backend.state("l1")
    assert state["state"] == "REVOKED"
    # l1's revoked hold still counts against the budget: 50 used, 60 needed → denied
    denied = await backend.acquire("l2", {"memory_budget_mb": 60, "ttl_ms": 1000})
    assert denied["status"] == ACQUIRE_DENIED


async def test_local_lease_budget_denied():
    backend = LocalLeaseBackend(memory_budget_mb=100)
    await backend.acquire("a", {"memory_budget_mb": 80, "ttl_ms": 1000})
    denied = await backend.acquire("b", {"memory_budget_mb": 80, "ttl_ms": 1000})
    assert denied["status"] == ACQUIRE_DENIED


async def test_supervisor_backend_denied_propagates(monkeypatch):
    # fake supervisor UDS server replying DENIED (short socket path — macOS
    # tmp dirs exceed the AF_UNIX 104-byte limit)
    import asyncio

    sock = "/tmp/fc-test-794.sock"
    try:
        os.unlink(sock)
    except FileNotFoundError:
        pass

    async def _server(reader, writer):
        await reader.readline()
        writer.write(
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"status": "DENIED", "reason": "red_watermark"}}).encode()
            + b"\n"
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(_server, sock)
    try:
        async with server:
            monkeypatch.delenv("FUSION_FACTORY_LEASE_BACKEND", raising=False)
            backend = make_lease_backend({"socket_path": sock, "memory_budget_mb": 100})
            grant = await backend.acquire("l1", {"memory_budget_mb": 10})
            assert grant["status"] == ACQUIRE_DENIED
            assert grant["reason"] == "red_watermark"
    finally:
        try:
            os.unlink(sock)
        except FileNotFoundError:
            pass


def test_backend_fallback_local_when_socket_absent():
    backend = make_lease_backend({"socket_path": "/tmp/definitely-not-here.sock", "memory_budget_mb": 5})
    assert isinstance(backend, LocalLeaseBackend)


# ── order store lease binding ──


async def test_order_lease_binding_lifecycle(store):
    s, order = store
    await s.bind_lease(order["order_no"], "factory:repo:issue-9", "running")
    o = await s.get_order(order["order_no"])
    assert o["lease_id"] == "factory:repo:issue-9" and o["line_state"] == "running" and o["paused_by_lease"] == 0
    await s.mark_paused_by_lease(order["order_no"], "build")
    o = await s.get_order(order["order_no"])
    assert o["line_state"] == "PAUSED_BY_LEASE" and o["paused_by_lease"] == 1
    await s.resume_from_lease(order["order_no"])
    o = await s.get_order(order["order_no"])
    assert o["line_state"] == "running" and o["paused_by_lease"] == 0
    await s.settle_line(order["order_no"], "done")
    o = await s.get_order(order["order_no"])
    assert o["line_state"] == "done"
    with pytest.raises(ValueError):
        await s.settle_line(order["order_no"], "bogus")


async def test_order_lease_migration_on_old_db(tmp_path):
    # pre-#794 DB: orders table without the lease columns must migrate on connect
    import aiosqlite

    db_path = str(tmp_path / "old.db")
    db = await aiosqlite.connect(db_path)
    await db.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE, lead_id INTEGER NOT NULL DEFAULT 0,"
        " capability TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', price_cny INTEGER NOT NULL DEFAULT 0,"
        " repo TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT 'created', artifacts TEXT NOT NULL DEFAULT '{}',"
        " draft_sow TEXT NOT NULL DEFAULT '', draft_tad TEXT NOT NULL DEFAULT '', test_report TEXT NOT NULL DEFAULT '',"
        " created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)"
    )
    await db.execute("INSERT INTO orders(order_no, lead_id) VALUES('ORD-2026-001', 1)")
    await db.commit()
    await db.close()
    s = OrderStore(db_path)
    await s.connect()
    o = await s.get_order("ORD-2026-001")
    assert o["lease_id"] == "" and o["paused_by_lease"] == 0
    await s.close()


# ── runner ──


async def test_runner_happy_path(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = []

    async def executor(station, ctx):
        calls.append(station)
        return {
            "ok": True,
            "detail": {"station": station},
            "tokens": {"prompt_tokens": 10, "cached_tokens": 5, "completion_tokens": 3},
        }

    runner = FactoryLineRunner(_cfg(), station_executor=executor)
    ctx = {
        "order_no": "",
        "issue_ref": "r#1",
        "issue_number": 1,
        "issue_body": "do it",
        "task_type": "bugfix",
        "base_commit": "abc",
    }
    result = await runner.run(ctx)
    assert result["line_state"] == LINE_DONE
    assert result["ci_passed"] is True and result["first_pass_ci"] is True
    assert result["trace_path"] and Path(result["trace_path"]).is_file()
    assert result["token_metrics"]["total_cached_tokens"] == 5


async def test_runner_verify_gates_deliver(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = []

    async def executor(station, ctx):
        calls.append(station)
        return {"ok": True, "detail": {}}

    cfg = _cfg(verification={"commands": [{"name": "fail_check", "cmd": "exit 1"}]})
    runner = FactoryLineRunner(cfg, station_executor=executor)
    ctx = {"issue_ref": "r#1", "issue_number": 1, "issue_body": "x", "task_type": "test_gen"}
    result = await runner.run(ctx)
    assert result["line_state"] == LINE_FAILED
    assert result["failed_station"] == "verify"
    assert "deliver" not in calls
    assert result["ci_passed"] is False and result["first_pass_ci"] is False


async def test_runner_production_register_precedes_build(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = []

    async def executor(station, ctx):
        calls.append(station)
        if station == "production_register":
            return {"ok": True, "detail": {"run_id": "run-1", "build_version": 1}}
        return {"ok": True, "detail": {}}

    runner = FactoryLineRunner(_cfg(), station_executor=executor)
    result = await runner.run({"issue_ref": "r#1", "issue_body": "x", "task_type": "bugfix", "base_commit": "abc"})
    assert result["line_state"] == LINE_DONE
    assert "production_register" in calls
    assert calls.index("production_register") < calls.index("build")


async def test_runner_production_register_failure_blocks_build(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    calls = []

    async def executor(station, ctx):
        calls.append(station)
        if station == "production_register":
            return {"ok": False, "detail": {"reason": "registration rejected: no frozen manifest"}}
        return {"ok": True, "detail": {}}

    runner = FactoryLineRunner(_cfg(), station_executor=executor)
    result = await runner.run({"issue_ref": "r#1", "issue_body": "x", "task_type": "bugfix", "base_commit": "abc"})
    assert result["line_state"] == LINE_FAILED
    assert result["failed_station"] == "build"
    assert "build" not in calls
    assert result["detail"]["reason"] == "production_register_failed"


async def test_runner_build_retries_bounded(tmp_path):
    attempts = {"n": 0}

    async def executor(station, ctx):
        if station == "build":
            attempts["n"] += 1
            return {"ok": False, "detail": {"err": "compile"}}
        return {"ok": True, "detail": {}}

    cfg = _cfg(verification={"commands": []})
    cfg.max_retries = 3
    runner = FactoryLineRunner(cfg, station_executor=executor)
    result = await runner.run({"issue_ref": "r#1", "issue_body": "x", "task_type": "refactor"})
    assert result["line_state"] == LINE_FAILED and result["failed_station"] == "build"
    assert attempts["n"] == 3


async def test_runner_lease_revoke_pauses_and_resume(tmp_path, monkeypatch, store):
    s, order = store
    monkeypatch.setenv("FUSION_TRACES_DIR", str(tmp_path / "traces"))
    cfg = _cfg(verification={"commands": [{"name": "ok", "cmd": "true"}]})
    runner = FactoryLineRunner(cfg, order_store=s)
    runner.revoke_lease("factory:dahai80/fusion-cli:issue-1")
    ctx = {
        "order_no": order["order_no"],
        "issue_ref": "r#1",
        "issue_number": 1,
        "issue_body": "x",
        "task_type": "bugfix",
        "base_commit": "abc",
    }
    result = await runner.run(ctx)
    assert result["line_state"] == LINE_PAUSED_BY_LEASE and result["reason"] == "lease_revoked"
    o = await s.get_order(order["order_no"])
    assert o["paused_by_lease"] == 1 and o["line_state"] == "PAUSED_BY_LEASE"
    await s.resume_from_lease(order["order_no"])
    runner.resume()
    result2 = await runner.run(ctx, start_from=0)
    assert result2["line_state"] == LINE_DONE
    o = await s.get_order(order["order_no"])
    assert o["line_state"] == "done"


async def test_runner_station_pause(tmp_path):
    runner = FactoryLineRunner(_cfg(), station_executor=None)
    runner.pause()
    result = await runner.run({"issue_ref": "r#1", "issue_body": "x", "task_type": "bugfix"})
    assert result["line_state"] == LINE_PAUSED_BY_LEASE and result["reason"] == "station_pause"
    assert result["paused_station"] == "accept"


async def test_runner_rejected_task_type():
    runner = FactoryLineRunner(_cfg(), station_executor=None)
    result = await runner.run({"issue_ref": "r#1", "issue_body": "x", "task_type": "feature"})
    assert result["line_state"] == LINE_FAILED and result["failed_station"] == "accept"


# ── quoting ──


class _Step:
    def __init__(self, tokens):
        self.tokens = tokens


class _Exec:
    def __init__(self, workflow_id, tokens):
        self.workflow_id = workflow_id
        self.steps = [_Step(tokens)]


class _Engine:
    def __init__(self, execs):
        self._execs = execs

    def list_executions(self, limit=100):
        return self._execs


def _tok(total, cached=0):
    return {"prompt_tokens": total - cached, "cached_tokens": cached, "completion_tokens": 100, "total_tokens": total}


def test_quote_p80_anchor_and_determinism():
    engine = _Engine([_Exec("wf", _tok(1000)), _Exec("wf", _tok(2000)), _Exec("wf", _tok(3000))])
    q1 = quote_order(engine, "wf", complexity="standard", est_price_cny=10000, token_cost_cny_per_mtok=5.0)
    q2 = quote_order(engine, "wf", complexity="standard", est_price_cny=10000, token_cost_cny_per_mtok=5.0)
    assert q1 == q2
    assert q1["p80_tokens"] == 3000
    assert q1["samples"] == 3
    assert q1["bounded"] is True
    assert q1["price_cny"] <= 10000


def test_quote_complexity_coefficients():
    engine = _Engine([_Exec("wf", _tok(1_000_000))])
    simple = quote_order(engine, "wf", complexity="simple", est_price_cny=0, token_cost_cny_per_mtok=1.0)
    standard = quote_order(engine, "wf", complexity="standard", est_price_cny=0, token_cost_cny_per_mtok=1.0)
    complex_ = quote_order(engine, "wf", complexity="complex", est_price_cny=0, token_cost_cny_per_mtok=1.0)
    assert simple["complexity_coefficient"] == 1.0
    assert standard["complexity_coefficient"] == 1.6
    assert complex_["complexity_coefficient"] == 2.8
    assert simple["anchor_price_cny"] < standard["anchor_price_cny"] < complex_["anchor_price_cny"]
    assert simple["price_cny"] == simple["anchor_price_cny"]


def test_quote_kv_cache_discount(monkeypatch):
    engine = _Engine(
        [
            _Exec(
                "wf",
                {
                    "prompt_tokens": 1_000_000,
                    "cached_tokens": 500_000,
                    "completion_tokens": 0,
                    "total_tokens": 1_000_000,
                },
            )
        ]
    )
    monkeypatch.setenv("FUSION_FACTORY_KV_DISCOUNT", "0.5")
    q = quote_order(engine, "wf", complexity="simple", est_price_cny=0, token_cost_cny_per_mtok=1.0)
    assert q["cache_hit_ratio"] == 0.5
    assert q["kv_cache_discount"] == 0.75
    base = 1_000_000 / 1_000_000 * 1.0 * 1.0
    assert q["anchor_price_cny"] == round(base * 0.75, 2)


def test_quote_no_history_reports_reason():
    q = quote_order(None, "wf", complexity="simple", est_price_cny=0, token_cost_cny_per_mtok=1.0)
    assert q["samples"] == 0 and "no_token_history" in q["reason"]
    assert q["p80_tokens"] == 0


def test_quote_bad_complexity_rejected():
    with pytest.raises(ValueError) as e:
        quote_order(None, "wf", complexity="huge")
    assert "unknown complexity" in str(e.value)


def test_quote_bound_into_order(store):
    s, order = store
    q = quote_order(
        None, "wf", complexity="standard", est_price_cny=int(order["price_cny"]), token_cost_cny_per_mtok=0.0
    )

    async def _bind():
        await s.audit(order["order_no"], "quote_bound", {k: q[k] for k in ("price_cny", "complexity", "p80_tokens")})

    import asyncio

    asyncio.run(_bind())
    # audit chain still verifies after quote binding
    assert asyncio.run(s.audit_verify()) is True
