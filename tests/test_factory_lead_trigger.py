# Factory lead trigger (operator architecture 2026-12-29): the scheduling loop
# belongs to cowork (the workflow engine), never to factory-ai (the passive
# ledger). The trigger polls factory-ai lead.export over the loopback HTTP
# control plane, selects scouted leads that carry a known budget and have no
# factory-ai project binding yet, and dispatches one factory_ring run per lead
# in-process — the exact same path as POST /api/dispatch. Default OFF; the G1
# human gate is never bypassed (the ring stops at gate_g1).


from fusion_cowork.factory.lead_trigger import (
    FactoryTriggerConfig,
    poll_once,
    select_candidates,
)


def _row(lead_id="lead-1", canonical="freelancer:111", stage="", budget=None, project_id=111):
    record = {"canonical_id": canonical, "project_id": project_id, "title": "t"}
    if budget is not None:
        record["budget"] = budget
    return {
        "id": lead_id,
        "source": "platform",
        "external_ref": canonical,
        "canonical_id": canonical,
        "stage": stage,
        "record": record,
    }


def _cfg(**kw):
    base = dict(
        enabled=True,
        interval_minutes=30,
        batch_limit=3,
        factory_api_url="http://127.0.0.1:11519",
        workflow_id="factory_ring",
        studio_team="biz",
        guard_url="",
        timeout_seconds=10.0,
    )
    base.update(kw)
    return FactoryTriggerConfig(**base)


def test_config_defaults_disabled():
    cfg = FactoryTriggerConfig.from_env(env={})
    assert cfg.enabled is False
    assert cfg.interval_minutes > 0
    assert cfg.batch_limit >= 1
    assert cfg.workflow_id == "factory_ring"
    assert cfg.factory_api_url == ""
    assert cfg.studio_team == ""


def test_config_env_override():
    cfg = FactoryTriggerConfig.from_env(
        env={
            "FUSION_COWORK_FACTORY_TRIGGER": "on",
            "FUSION_COWORK_FACTORY_TRIGGER_INTERVAL_MINUTES": "15",
            "FUSION_COWORK_FACTORY_TRIGGER_BATCH": "5",
            "FUSION_FACTORY_API_URL": "http://127.0.0.1:11519",
            "FUSION_COWORK_FACTORY_TRIGGER_TEAM": "biz",
        }
    )
    assert cfg.enabled is True
    assert cfg.interval_minutes == 15
    assert cfg.batch_limit == 5
    assert cfg.studio_team == "biz"


def test_select_candidates_keeps_only_scouted_with_budget_and_no_project():
    rows = [
        _row("lead-1", stage="", budget={"minimum": 50, "maximum": 200}),
        _row("lead-2", stage="scouted", budget={"minimum": 80, "maximum": 250}),
        # already analyzed/quoted/bid/rejected — never re-dispatched
        _row("lead-3", stage="quote_drafted", budget={"minimum": 100, "maximum": 300}),
        _row("lead-4", stage="rejected"),
        _row("lead-5", stage="bid_submitted"),
        # no budget known — skipped until the factory-ai backfill fills it
        _row("lead-6", stage=""),
        _row("lead-7", stage="scouted", budget={"minimum": 90, "maximum": 150}),
    ]
    out = select_candidates(rows, dispatched_lead_ids={"lead-7"}, batch=10)
    assert [c.lead_id for c in out] == ["lead-1", "lead-2"]


def test_select_candidates_respects_batch_cap():
    rows = [_row(f"lead-{i}", budget={"minimum": 50, "maximum": 200}) for i in range(10)]
    out = select_candidates(rows, dispatched_lead_ids=set(), batch=3)
    assert len(out) == 3


async def test_poll_once_dispatches_ring_per_candidate():
    calls = []

    async def rpc(method, params):
        calls.append((method, params))
        if method == "lead.export":
            return {
                "hidden_count": 0,
                "rows": [
                    _row("lead-1", budget={"minimum": 50, "maximum": 200}),
                    _row("lead-2", stage="scouted", budget={"minimum": 80, "maximum": 250}),
                ],
            }
        if method == "project.list":
            return {"projects": [{"id": "ai-0001", "lead_id": "lead-2"}]}
        if method == "project.create":
            return {"id": f"ai-{params.get('lead_id')}"}
        raise AssertionError(f"unexpected method {method}")

    dispatched_params = []

    async def dispatch(workflow_id, params, trace_context):
        dispatched_params.append((workflow_id, dict(params), dict(trace_context)))
        return {"run_id": f"run-{params['lead_id']}"}

    out = await poll_once(_cfg(), rpc=rpc, dispatch=dispatch)
    assert out == {"dispatched": ["lead-1"], "skipped_existing": ["lead-2"], "errors": []}
    assert [c for c in calls if c[0] == "project.create"] == [("project.create", {"lead_id": "lead-1"})]
    # dispatch params bind the ring to one real lead/project (task #2 contract)
    workflow_id, params, trace = dispatched_params[0]
    assert workflow_id == "factory_ring"
    assert params["project_ref"] == "freelancer:111"
    assert params["lead_id"] == "lead-1"
    assert params["studio_team"] == "biz"
    # the gate node derives its factory-ai approval binding from these params —
    # without factory_api_url the parked gate registers no daemon approval row
    # and the Business page card never appears (2026-12-30 empty-page incident)
    assert params["factory_api_url"] == _cfg().factory_api_url
    assert trace["source"] == "factory_lead_trigger"


async def test_poll_once_dispatch_error_does_not_stop_the_batch():
    async def rpc(method, params):
        if method == "lead.export":
            return {
                "hidden_count": 0,
                "rows": [
                    _row("lead-1", "freelancer:111", budget={"minimum": 50, "maximum": 200}),
                    _row("lead-2", "freelancer:222", budget={"minimum": 80, "maximum": 250}, project_id=222),
                ],
            }
        if method == "project.list":
            return {"projects": []}
        if method == "project.create":
            return {"id": f"ai-{params.get('lead_id')}"}
        raise AssertionError(f"unexpected method {method}")

    async def dispatch(workflow_id, params, trace_context):
        if params["lead_id"] == "lead-1":
            raise RuntimeError("engine busy")
        return {"run_id": "run-2"}

    out = await poll_once(_cfg(), rpc=rpc, dispatch=dispatch)
    assert out["dispatched"] == ["lead-2"]
    assert len(out["errors"]) == 1
    assert "lead-1" in out["errors"][0]["lead_id"]


async def test_poll_once_refuses_without_studio_team():
    async def rpc(method, params):  # pragma: no cover - must not be called
        raise AssertionError("rpc must not run when config is incomplete")

    dispatched = []

    async def dispatch(workflow_id, params, trace_context):
        dispatched.append(params)
        return {}

    out = await poll_once(_cfg(studio_team=""), rpc=rpc, dispatch=dispatch)
    assert dispatched == []
    assert out == {"dispatched": [], "skipped_existing": [], "errors": []}


def test_seed_factory_trigger_task_no_unknown_kwargs():
    # live failure 2026-12-30: seeding passed tags= to
    # TaskScheduler.add_interval_task, which does not accept it — the whole
    # trigger failed to seed (exception caught+logged, daemon stayed up).
    # Guard: every kwarg at the web_api call site must exist in the real
    # TaskScheduler.add_interval_task signature.
    import inspect
    import re

    from fusion_cowork.engine.scheduler import TaskScheduler

    src = inspect.getsource(__import__("fusion_cowork.server.web_api", fromlist=["x"]))
    m = re.search(r"scheduler\.add_interval_task\((.*?)\)\n", src, re.S)
    assert m, "add_interval_task call not found in web_api"
    call_body = m.group(1)
    kw = set(re.findall(r"(\w+)\s*=", call_body))
    kw -= {"lambda"}  # executor lambdas
    sig = set(inspect.signature(TaskScheduler.add_interval_task).parameters)
    bad = {k for k in kw if k not in sig and k not in {"self"}}
    assert bad == set(), f"add_interval_task call uses unknown kwargs: {bad}"


import asyncio


def test_poll_once_project_list_bare_array():
    # live failure 2026-12-30: daemon project.list returns a bare JSON array,
    # not {"projects": [...]} — poll_once crashed with
    # "'list' object has no attribute 'get'" and the cycle errored.
    async def rpc(method, params):
        if method == "lead.export":
            return {
                "rows": [
                    {
                        "id": "lead-1",
                        "stage": "scouted",
                        "record": {"budget": {"minimum": 100}, "canonical_id": "c1", "title": "t"},
                    },
                ]
            }
        if method == "project.list":
            return [{"id": "ai-0001", "lead_id": "lead-2"}]
        if method == "project.create":
            return {"id": "ai-0002"}
        raise AssertionError(method)

    dispatched = []

    async def dispatch(workflow_id, params, trace_context):
        dispatched.append(params)
        return {"run_id": "run_x"}

    cfg = FactoryTriggerConfig(enabled=True, factory_api_url="http://x", studio_team="freelancer-business")
    out = asyncio.run(poll_once(cfg, rpc=rpc, dispatch=dispatch))
    assert [p["lead_id"] for p in dispatched] == ["lead-1"]
    assert out["dispatched"] == ["lead-1"]
    assert out["errors"] == []


def test_restored_trigger_task_rebinds_cycle_executor(tmp_path, monkeypatch):
    # live failure 2026-12-30 11:37 CST: after a daemon restart the restored
    # factory-lead-trigger task was re-bound by the generic demand-mail-rail
    # rebind loop to _make_task_executor("factory_ring"), which starts a bare
    # factory_ring run with no lead/project params on every fire (scout fails
    # "no evidence sink") instead of polling. The trigger seeding's
    # "task already present" path must re-bind the cycle executor itself.
    import asyncio

    from fastapi.testclient import TestClient

    from fusion_cowork.engine.scheduler import TaskScheduler, TaskStatus
    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.factory.lead_trigger import (
        ENV_ENABLED,
        ENV_FACTORY_URL,
        ENV_TEAM,
    )
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-trigger")
    monkeypatch.setenv(ENV_ENABLED, "on")
    monkeypatch.setenv(ENV_TEAM, "freelancer-business")
    monkeypatch.setenv(ENV_FACTORY_URL, "http://127.0.0.1:1")

    calls = {"poll": 0}

    async def fake_poll_once(cfg, rpc, dispatch):
        calls["poll"] += 1
        return {"dispatched": [], "skipped_existing": [], "errors": []}

    monkeypatch.setattr(web_api, "poll_once", fake_poll_once)

    eng = WorkflowEngine()
    sched = TaskScheduler()
    tid = sched.add_interval_task("factory-lead-trigger", "factory_ring", minutes=30, executor=None)
    task = sched.get_task(tid)
    task.status = TaskStatus.PAUSED
    sched._executors_paused[tid] = True  # mimic auto-pause at restore

    app = web_api.create_web_app(
        engine=eng,
        scheduler=sched,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
    )
    with TestClient(app):
        ex = sched._executors.get(tid)
        assert ex is not None, "trigger task executor not re-bound on startup"
        assert sched.get_task(tid).status == TaskStatus.ACTIVE
        asyncio.run(ex())
        assert calls["poll"] == 1, "re-bound executor must run the trigger cycle, not a bare workflow start"


def test_restored_paused_trigger_task_resumes(tmp_path, monkeypatch):
    # live 2026-12-30 14:00 CST: after restart the trigger task came back
    # PAUSED with no auto-pause marker (run_count 0, next_run null) — the
    # re-bind alone left it dormant forever. The existing-task path must
    # resume the task it re-binds.
    import asyncio

    from fastapi.testclient import TestClient

    from fusion_cowork.engine.scheduler import TaskScheduler, TaskStatus
    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.factory.lead_trigger import (
        ENV_ENABLED,
        ENV_FACTORY_URL,
        ENV_TEAM,
    )
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-trigger")
    monkeypatch.setenv(ENV_ENABLED, "on")
    monkeypatch.setenv(ENV_TEAM, "freelancer-business")
    monkeypatch.setenv(ENV_FACTORY_URL, "http://127.0.0.1:1")

    calls = {"poll": 0}

    async def fake_poll_once(cfg, rpc, dispatch):
        calls["poll"] += 1
        return {"dispatched": [], "skipped_existing": [], "errors": []}

    monkeypatch.setattr(web_api, "poll_once", fake_poll_once)

    eng = WorkflowEngine()
    sched = TaskScheduler()
    tid = sched.add_interval_task("factory-lead-trigger", "factory_ring", minutes=30, executor=None)
    sched.get_task(tid).status = TaskStatus.PAUSED  # no auto-pause marker

    app = web_api.create_web_app(
        engine=eng,
        scheduler=sched,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
    )
    with TestClient(app):
        assert sched.get_task(tid).status == TaskStatus.ACTIVE, "paused trigger task must resume on re-bind"
        asyncio.run(sched._executors[tid]())
        assert calls["poll"] == 1


# ---------------------------------------------------------------------------
# G1 auto-discard rule (2026-12-31): a gate the operator does not decide
# within the TTL is a discarded lead, never a backlog item.
# ---------------------------------------------------------------------------

import time as _time

from fusion_cowork.factory.lead_trigger import sweep_stale_gates


def _approval(id=7, requested="2026-12-30T11:46:28Z", project="proj-1", status="pending", action="quote-approve"):
    return {"id": id, "action": action, "status": status, "requested_at": requested, "project_id": project}


def _rpc_recorder(approvals, calls):
    async def rpc(method, params):
        calls.append((method, params))
        if method == "approval.list":
            return {"approvals": approvals}
        return {}

    return rpc


async def test_stale_gate_is_rejected_and_lead_tombstoned():
    calls = []
    now = _time.time()
    approvals = [_approval(id=35, requested=_iso(now - 48 * 3600))]
    rows = [_row(lead_id="lead-1", canonical="freelancer:111")]
    projects = [{"id": "proj-1", "lead_id": "lead-1"}]
    out = await sweep_stale_gates(_cfg(), _rpc_recorder(approvals, calls), approvals, rows, projects, now_ts=now)
    methods = [m for m, _ in calls]
    assert "approval.decide" in methods
    decide = next(p for m, p in calls if m == "approval.decide")
    assert decide == {"id": 35, "decision": "reject"}
    put = next(p for m, p in calls if m == "stage.put")
    assert put["canonical_id"] == "freelancer:111"
    assert put["stage"] == "rejected"
    assert out["rejected"] == [35]
    assert out["errors"] == []


async def test_fresh_gate_and_decided_gates_are_never_touched():
    calls = []
    now = _time.time()
    fresh = dict(_approval(id=50), requested_at=_iso(now - 3600))
    decided = dict(_approval(id=35), status="rejected")
    other = dict(_approval(id=9, action="delivery-approve"))
    out = await sweep_stale_gates(
        _cfg(), _rpc_recorder([fresh, decided, other], calls), [fresh, decided, other], [], [], now_ts=now
    )
    assert out["rejected"] == []
    assert calls == [], "no mutations without a stale gate"


async def test_unparsable_timestamp_is_skipped_not_discarded():
    calls = []
    broken = dict(_approval(id=77), requested_at="not-a-timestamp")
    out = await sweep_stale_gates(_cfg(), _rpc_recorder([broken], calls), [broken], [], [], now_ts=_time.time())
    assert out["rejected"] == []
    assert calls == [], "undatable gate must not be mutated"


async def test_ttl_disabled_keeps_everything():
    calls = []
    approvals = [_approval(id=35)]
    out = await sweep_stale_gates(_cfg(gate_ttl_hours=0), _rpc_recorder(approvals, calls), approvals, [], [], now_ts=0)
    assert out["rejected"] == []
    assert [m for m, _ in calls if m != "approval.list"] == []


def _iso(epoch: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_iso(0)  # defined before first test use
