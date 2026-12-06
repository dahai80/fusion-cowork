"""Issue #722: per-turn descriptive state note on node inputs — completed/remaining/failed nodes +
delivered-predicate status, descriptive only (no imperative phrasing). Long runs and resumed runs
carry the note; short runs get zero input change."""

import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine


class CaptureNode(BaseNode):
    name = "cap722"
    display_name = "Capture"
    category = NodeCategory.LOGIC
    description = "test: captures its input"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(
            status=NodeStatus.SUCCESS, data={"seen_state": dict(inputs.get("_run_state") or {}), "ok": True}
        )


class FailNode(BaseNode):
    name = "fail722"
    display_name = "Fail"
    category = NodeCategory.LOGIC
    description = "test: always fails"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.FAILED, error="no")


@pytest.fixture(autouse=True)
def _register():
    NodeRegistry.register(CaptureNode, force=True)
    NodeRegistry.register(FailNode, force=True)
    yield
    NodeRegistry.unregister(CaptureNode.name)
    NodeRegistry.unregister(FailNode.name)


def _long_wf(n=8):
    wf = Workflow(name="wf722-long")
    for i in range(n):
        wf.add_node(CaptureNode(node_id=f"n{i}"))
        if i:
            wf.connect(f"n{i - 1}", f"n{i}")
    return wf


@pytest.mark.asyncio
async def test_short_run_no_note():
    engine = WorkflowEngine()
    wf = Workflow(name="wf722-short")
    wf.add_node(CaptureNode(node_id="only"))
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status.value == "success"
    assert exec_result.steps[0].output_data["seen_state"] == {}


@pytest.mark.asyncio
async def test_long_run_note_present_and_descriptive():
    engine = WorkflowEngine()
    exec_result = await engine.execute(_long_wf(8), initial_input={})
    assert exec_result.status.value == "success"
    last = exec_result.steps[-1].output_data["seen_state"]
    assert last["completed_count"] == 7
    assert last["remaining_count"] == 0
    assert last["delivered_predicate"] == "not_applicable"
    assert last["note"].startswith("run state (descriptive):")
    assert last["resumed"] is False


@pytest.mark.asyncio
async def test_note_counts_failed_nodes():
    engine = WorkflowEngine()
    wf = _long_wf(8)
    wf.add_node(FailNode(node_id="f1"))
    f1 = wf.nodes.get("f1")
    f1.config.continue_on_error = True
    wf.add_node(CaptureNode(node_id="tail"))
    wf.connect("n7", "f1")
    wf.connect("f1", "tail")
    exec_result = await engine.execute(wf, initial_input={})
    tail = next(s for s in exec_result.steps if s.node_id == "tail")
    st = tail.output_data["seen_state"]
    assert "f1" in st["failed_or_denied"]
    assert st["failed_count"] >= 1


@pytest.mark.asyncio
async def test_resumed_short_run_still_gets_note():
    engine = WorkflowEngine()
    wf = Workflow(name="wf722-resume")
    wf.add_node(CaptureNode(node_id="a"))
    wf.add_node(CaptureNode(node_id="b"))
    wf.connect("a", "b")
    resume_steps = [
        {"node_id": "a", "status": "success", "output_data": {"ok": True}},
    ]
    exec_result = await engine.execute(wf, initial_input={}, resume_steps=resume_steps)
    assert exec_result.status.value == "success"
    b = next(s for s in exec_result.steps if s.node_id == "b")
    st = b.output_data["seen_state"]
    assert st["resumed"] is True
    assert st["completed_count"] == 1
    assert st["remaining_count"] == 0


@pytest.mark.asyncio
async def test_delivered_predicate_reported():
    engine = WorkflowEngine()
    wf = _long_wf(8)
    wf.delivery_required = True
    exec_result = await engine.execute(wf, initial_input={})
    st = exec_result.steps[-1].output_data["seen_state"]
    assert st["delivered_predicate"] == "not_yet_met"


def test_note_has_no_imperative_phrasing():
    engine = WorkflowEngine()
    note = engine._run_state_note(
        type(
            "S",
            (),
            {
                "workflow": Workflow(name="w"),
                "exec_id": "e",
                "execution": type("E", (), {"steps": []})(),
                "node_results": {},
                "passed_data": {},
                "completed_ids": set(),
                "resumed_from_snapshot": True,
            },
        )(),
        "n0",
    )
    text = str(note).lower()
    for banned in ("finish now", "continue", "must", "please", "do not", "should"):
        assert banned not in text, f"imperative phrasing leaked: {banned}"
