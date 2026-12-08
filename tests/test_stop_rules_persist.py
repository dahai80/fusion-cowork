# Stop-rule persistence: budget tracker snapshot rides the run-state row so a
# resumed run keeps its original stop-rule progress across a daemon restart
# (survey proposal 4 — serialize termination conditions with run state).
import asyncio
import json

from fusion_cowork.ai.budget import BudgetTracker
from fusion_cowork.engine.run_persistence import RunStateStore


def test_budget_tracker_roundtrip_restores_progress():
    pricing = {"default": {"input": 1.0, "output": 1.0}}
    t1 = BudgetTracker(max_budget_usd=1.0, enforce=True, pricing=pricing)
    t1.record_usage({"prompt_tokens": 1_200_000, "completion_tokens": 100_000})
    snap = t1.to_dict()
    t2 = BudgetTracker.from_dict(snap)
    assert t2.max_budget_usd == 1.0
    assert t2.enforce is True
    assert t2.record.total_tokens == 1_300_000
    assert abs(t2.record.cost_usd - snap["cost_usd"]) < 1e-9
    # Restored spend keeps the stop-rule armed: already over cap = exceeded.
    assert t2.is_exceeded() is True
    # And further usage is refused by the tracker contract.
    assert t2.record_usage({"prompt_tokens": 1}) is False


def test_budget_tracker_roundtrip_not_exceeded():
    t1 = BudgetTracker(max_budget_usd=10.0, enforce=True)
    t1.record_usage({"prompt_tokens": 10, "completion_tokens": 10})
    t2 = BudgetTracker.from_dict(t1.to_dict())
    assert t2.is_exceeded() is False
    assert t2.remaining_usd() > 0


def test_run_state_store_persists_budget_snapshot(tmp_path):
    store = RunStateStore(path=tmp_path / "run_states.db")
    record = {
        "run_id": "r1",
        "workflow_id": "w1",
        "workflow_name": "wf",
        "status": "paused",
        "steps": [],
        "directives": [],
        "budget": {"max_budget_usd": 5.0, "cost_usd": 1.25, "enforce": True},
    }
    store.save(record, paused_reason="manual")
    rows = store.load_active()
    assert len(rows) == 1
    assert json.loads(rows[0]["budget"])["cost_usd"] == 1.25
    store.close()


def test_run_state_store_budget_column_on_fresh_db(tmp_path):
    # Fresh DB: migrations run from version 0 — the budget column must exist.
    store = RunStateStore(path=tmp_path / "fresh.db")
    store.save({"run_id": "r", "status": "running", "budget": {}}, paused_reason="")
    rows = store.load_active()
    assert rows[0]["budget"] == "{}"
    store.close()


def test_registry_persists_and_restores_budget_tracker(tmp_path):

    from fusion_cowork.server.web_api import RunRegistry

    class FakeEngine:
        def __init__(self):
            self._budget_tracker = BudgetTracker(
                max_budget_usd=2.0,
                enforce=True,
                pricing={"default": {"input": 1.0, "output": 1.0}},
            )
            self._pause_events = {}

        def hitl_pending(self, run_id):
            return False

    engine = FakeEngine()
    store = RunStateStore(path=tmp_path / "rs.db")
    reg = RunRegistry(engine=engine, run_store=store)
    reg._runs["r1"] = {
        "run_id": "r1",
        "workflow_id": "w",
        "workflow_name": "wf",
        "status": "paused",
        "steps": [],
        "directives": [],
    }
    engine._budget_tracker.record_usage({"prompt_tokens": 2_500_000, "completion_tokens": 0})
    reg._persist("r1")
    rows = store.load_active()
    assert json.loads(rows[0]["budget"])["cost_usd"] > 0

    # New registry over the same store, engine without tracker — recovery attaches
    # the persisted snapshot instead of a fresh zero-progress tracker.
    engine2 = FakeEngine()
    engine2._budget_tracker = None
    reg2 = RunRegistry(engine=engine2, run_store=store)
    # Recovery parses workflow_def before reaching the budget attach — give it
    # a minimal parseable definition.
    row_fix = {
        "run_id": "r1",
        "workflow_def": {
            "id": "w",
            "name": "wf",
            "nodes": [{"id": "a", "name": "mock_success_stop_rules", "type": "tool"}],
            "edges": [],
        },
    }
    # Register a throwaway node class so Workflow.from_dict sees a valid node;
    # registry state is restored after the test per repo convention.
    from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult

    class MockSuccessStopRules(BaseNode):
        name = "mock_success_stop_rules"

        async def execute(self, inputs):
            return NodeResult(success=True, output={"ok": True})

    NodeRegistry.register(MockSuccessStopRules, force=True)
    store.save({**reg._runs["r1"], **row_fix}, paused_reason="manual")
    asyncio.run(reg2.recover_persisted())
    tracker = engine2._budget_tracker
    assert tracker is not None
    assert tracker.record.prompt_tokens == 2_500_000
    assert tracker.is_exceeded() is True
    store.close()
