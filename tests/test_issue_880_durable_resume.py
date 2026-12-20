"""Issue #880: durable node resume — deterministic topo order, input-hash step records, mismatch-on-replay error."""

from __future__ import annotations

import pytest

from fusion_cowork.engine.node import (
    BaseNode,
    NodeCategory,
    NodeRegistry,
    NodeResult,
    NodeStatus,
    register_node,
)
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, WorkflowStatus


@register_node
class Echo880Node(BaseNode):
    name = "echo_880"
    display_name = "Echo 880"
    category = NodeCategory.IO
    description = "issue #880: echo node"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"echo": dict(inputs), "seq": self.config.params.get("seq", 0)},
            summary="echo ok",
        )


def _echo_node(node_id: str, seq: int = 0):
    n = Echo880Node(node_id=node_id)
    n.config.params = {"seq": seq}
    return n


def _chain_wf() -> Workflow:
    wf = Workflow(name="durable-880")
    wf.add_node(_echo_node("a", 1))
    wf.add_node(_echo_node("b", 2))
    wf.add_node(_echo_node("c", 3))
    wf.connect("a", "b")
    wf.connect("b", "c")
    return wf


def _snapshots(execution) -> list:
    steps = []
    for s in execution.steps:
        if s.status.value in ("success", "completed"):
            steps.append(
                {
                    "node_id": s.node_id,
                    "node_name": s.node_name,
                    "status": "success",
                    "output_data": s.output_data,
                    "input_hash": getattr(s, "input_hash", ""),
                }
            )
    return steps


@pytest.fixture()
def _reg():
    register_node(Echo880Node)
    yield
    NodeRegistry.unregister("echo_880", force=True)


def test_topological_sort_deterministic_per_definition():
    orders = set()
    for _ in range(8):
        wf = Workflow(name="tie")
        wf.add_node(_echo_node("n1"))
        wf.add_node(_echo_node("n2"))
        wf.add_node(_echo_node("n3"))
        wf.connect("n1", "n3")
        wf.connect("n2", "n3")
        orders.add(tuple(wf.topological_sort()))
    # issue #880: Kahn FIFO is deterministic relative to the definition —
    # the same node/edge insertion order always sorts identically
    assert orders == {("n1", "n2", "n3")}, f"topo order not deterministic: {orders}"


@pytest.mark.asyncio
async def test_success_step_records_input_hash(_reg):
    engine = WorkflowEngine(hitl_pause=False)
    execution = await engine.execute(_chain_wf())
    assert execution.status == WorkflowStatus.SUCCESS, execution.error
    for s in execution.steps:
        assert getattr(s, "input_hash", ""), f"step {s.node_id} missing input_hash"


@pytest.mark.asyncio
async def test_resume_matching_snapshot_skips_rerun(_reg):
    engine1 = WorkflowEngine(hitl_pause=False)
    first = await engine1.execute(_chain_wf())
    assert first.status == WorkflowStatus.SUCCESS
    snapshots = _snapshots(first)
    assert len(snapshots) == 3

    engine2 = WorkflowEngine(hitl_pause=False)
    resumed = await engine2.execute(_chain_wf(), resume_steps=snapshots)
    assert resumed.status == WorkflowStatus.SUCCESS, resumed.error
    skipped = [s for s in resumed.steps if s.status == NodeStatus.SKIPPED]
    assert {s.node_id for s in skipped} == {"a", "b", "c"}, "completed nodes must be skipped, not rerun"


@pytest.mark.asyncio
async def test_resume_input_hash_mismatch_fails_loud(_reg):
    engine1 = WorkflowEngine(hitl_pause=False)
    first = await engine1.execute(_chain_wf())
    assert first.status == WorkflowStatus.SUCCESS
    snapshots = _snapshots(first)
    for snap in snapshots:
        if snap["node_id"] == "b":
            snap["input_hash"] = "deadbeef" + snap["input_hash"][8:]

    engine2 = WorkflowEngine(hitl_pause=False)
    resumed = await engine2.execute(_chain_wf(), resume_steps=snapshots)
    assert resumed.status == WorkflowStatus.FAILED, "stale snapshot must fail loud, not silently replay"
    assert "nondeterminism" in (resumed.error or "").lower(), resumed.error


@pytest.mark.asyncio
async def test_resume_legacy_snapshot_without_hash_skips(_reg):
    engine1 = WorkflowEngine(hitl_pause=False)
    first = await engine1.execute(_chain_wf())
    snapshots = _snapshots(first)
    for snap in snapshots:
        snap.pop("input_hash", None)

    engine2 = WorkflowEngine(hitl_pause=False)
    resumed = await engine2.execute(_chain_wf(), resume_steps=snapshots)
    assert resumed.status == WorkflowStatus.SUCCESS, resumed.error
    skipped = [s for s in resumed.steps if s.status == NodeStatus.SKIPPED]
    assert {s.node_id for s in skipped} == {"a", "b", "c"}
