import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, WorkflowStatus


class OkNode(BaseNode):
    name = "ok711"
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


class VerifyFailNode(BaseNode):
    name = "verify_objective_fail"
    display_name = "VerifyFail"
    category = NodeCategory.LOGIC
    description = "test: verification fails"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.FAILED, error="rubric not met")


@pytest.fixture(autouse=True)
def _register_nodes():
    NodeRegistry.register(OkNode, force=True)
    NodeRegistry.register(VerifyPassNode, force=True)
    NodeRegistry.register(VerifyFailNode, force=True)
    yield
    for cls in (OkNode, VerifyPassNode, VerifyFailNode):
        NodeRegistry._registry.pop(cls.name, None)


def _make_workflow(delivery_required, with_verify=True, verify_fail=False):
    wf = Workflow(name="wf711", delivery_required=delivery_required)
    wf.add_node(OkNode(node_id="ok1"))
    if with_verify:
        verify_cls = VerifyFailNode if verify_fail else VerifyPassNode
        wf.add_node(verify_cls(node_id="verify1"))
        wf.connect("ok1", "verify1")
    return wf


@pytest.mark.asyncio
async def test_delivery_required_no_verify_artifact_false():
    engine = WorkflowEngine()
    exec_result = await engine.execute(_make_workflow(delivery_required=True, with_verify=False), initial_input={})
    assert exec_result.status == WorkflowStatus.SUCCESS
    assert exec_result.delivered is False


@pytest.mark.asyncio
async def test_delivery_required_verify_pass_true():
    engine = WorkflowEngine()
    exec_result = await engine.execute(_make_workflow(delivery_required=True), initial_input={})
    assert exec_result.status == WorkflowStatus.SUCCESS
    assert exec_result.delivered is True


@pytest.mark.asyncio
async def test_delivery_required_verify_fail_false():
    engine = WorkflowEngine()
    exec_result = await engine.execute(_make_workflow(delivery_required=True, verify_fail=True), initial_input={})
    assert exec_result.status == WorkflowStatus.FAILED
    assert exec_result.delivered is False


@pytest.mark.asyncio
async def test_no_delivery_required_no_claim():
    engine = WorkflowEngine()
    exec_result = await engine.execute(_make_workflow(delivery_required=False), initial_input={})
    assert exec_result.status == WorkflowStatus.SUCCESS
    assert exec_result.delivered is None


def test_delivery_required_roundtrip():
    wf = Workflow(name="wf711b", delivery_required=True)
    data = wf.to_dict()
    assert data["delivery_required"] is True
    restored = Workflow.from_dict(data)
    assert restored.delivery_required is True
    legacy = Workflow.from_dict({"name": "legacy"})
    assert legacy.delivery_required is False
