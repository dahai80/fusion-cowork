"""Issue #720: three-way terminal classification on run results — delivered_ok / task_failed /
termination_failure, reported separately in aggregation (a cap death with all nodes ok is not a plain failure)."""

import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, WorkflowStatus


class OkNode(BaseNode):
    name = "ok720"
    display_name = "OK"
    category = NodeCategory.LOGIC
    description = "test: always succeeds"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True})


class VerifyPassNode(BaseNode):
    name = "verify_objective"
    display_name = "Verify"
    category = NodeCategory.LOGIC
    description = "test: verification passes"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"verdict": "pass"})


class BoomNode(BaseNode):
    name = "boom720"
    display_name = "Boom"
    category = NodeCategory.LOGIC
    description = "test: always fails"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.FAILED, error="task went wrong")


class _OverBudgetTracker:
    def __init__(self, max_budget_usd=1.0):
        from fusion_cowork.ai.budget import BudgetRecord

        self.max_budget_usd = max_budget_usd
        self.record = BudgetRecord(cost_usd=99.0)

    def is_exceeded(self, graph_id: str = "") -> bool:
        return True


@pytest.fixture(autouse=True)
def _register_nodes():
    for cls in (OkNode, VerifyPassNode, BoomNode):
        NodeRegistry.register(cls, force=True)
    yield
    for cls in (OkNode, VerifyPassNode, BoomNode):
        NodeRegistry.unregister(cls.name)


@pytest.mark.asyncio
async def test_success_run_is_delivered_ok():
    engine = WorkflowEngine()
    wf = Workflow(name="wf720a")
    wf.add_node(OkNode(node_id="ok1"))
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status == WorkflowStatus.SUCCESS
    assert exec_result.terminal_class == "delivered_ok"
    assert exec_result.terminal_reason is None


@pytest.mark.asyncio
async def test_delivery_required_success_without_verify_is_task_failed():
    engine = WorkflowEngine()
    wf = Workflow(name="wf720b", delivery_required=True)
    wf.add_node(OkNode(node_id="ok1"))
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status == WorkflowStatus.SUCCESS
    assert exec_result.delivered is False
    assert exec_result.terminal_class == "task_failed"
    assert exec_result.terminal_reason == "success_without_delivery"


@pytest.mark.asyncio
async def test_delivery_required_verify_pass_is_delivered_ok():
    engine = WorkflowEngine()
    wf = Workflow(name="wf720c", delivery_required=True)
    wf.add_node(OkNode(node_id="ok1"))
    wf.add_node(VerifyPassNode(node_id="v1"))
    wf.connect("ok1", "v1")
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status == WorkflowStatus.SUCCESS
    assert exec_result.delivered is True
    assert exec_result.terminal_class == "delivered_ok"


@pytest.mark.asyncio
async def test_plain_failure_is_task_failed():
    engine = WorkflowEngine()
    wf = Workflow(name="wf720d")
    wf.add_node(BoomNode(node_id="b1"))
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status == WorkflowStatus.FAILED
    assert exec_result.terminal_class == "task_failed"


@pytest.mark.asyncio
async def test_budget_death_is_termination_failure():
    engine = WorkflowEngine(budget_tracker=_OverBudgetTracker())
    wf = Workflow(name="wf720e")
    wf.add_node(OkNode(node_id="ok1"))
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status == WorkflowStatus.FAILED
    assert exec_result.terminal_class == "termination_failure"
    assert exec_result.terminal_reason == "budget_exhausted"


def test_runs_list_aggregates_rates(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine import WorkflowEngine
    from fusion_cowork.server import web_api

    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.delenv("FUSION_COWORK_WEB_API_KEY", raising=False)
    engine = WorkflowEngine()
    app = web_api.create_web_app(engine=engine, dist_dir=tmp_path / "no-dist", store_root=tmp_path / "store")
    reg = app.state.run_registry

    def mk(rid, status, tc=None):
        rec = {
            "run_id": rid,
            "workflow_id": "wf",
            "workflow_name": "wf",
            "status": status,
            "created_at": 1.0,
        }
        if tc:
            rec["terminal_class"] = tc
        return rec

    reg._runs = {
        "r1": mk("r1", "success", "delivered_ok"),
        "r2": mk("r2", "failed", "task_failed"),
        "r3": mk("r3", "failed", "termination_failure"),
        "r4": mk("r4", "running"),
    }
    client = TestClient(app)
    resp = client.get("/api/runs")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 4
    assert all("terminal_stats" not in r for r in body["runs"])
    stats = body["terminal_stats"]
    assert stats["counts"] == {
        "delivered_ok": 1,
        "task_failed": 1,
        "termination_failure": 1,
        "unclassified": 1,
    }
    assert stats["task_failed_rate"] == 0.3333
    assert stats["termination_failure_rate"] == 0.3333
