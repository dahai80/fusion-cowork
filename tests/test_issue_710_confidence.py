import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine


class ProducerNode(BaseNode):
    name = "conf_producer710"
    display_name = "Producer"
    category = NodeCategory.LOGIC
    description = "test: annotated producer"

    def __init__(self, node_id="", confidence=None, **kwargs):
        super().__init__(node_id=node_id)
        self._confidence = confidence

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"value": "v1"}, confidence=self._confidence)


class ConsumerNode(BaseNode):
    name = "conf_consumer710"
    display_name = "Consumer"
    category = NodeCategory.LOGIC
    description = "test: opt-in re-verify consumer"
    reverify_on_low_confidence = True

    def __init__(self, node_id="", **kwargs):
        super().__init__(node_id=node_id)
        self.calls: list = []

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls.append(dict(inputs))
        if inputs.get("_reverify"):
            return NodeResult(status=NodeStatus.SUCCESS, data={"value": "verified"}, confidence=0.9)
        return NodeResult(status=NodeStatus.SUCCESS, data={"value": "raw"})


class PlainConsumerNode(BaseNode):
    name = "conf_plain710"
    display_name = "Plain"
    category = NodeCategory.LOGIC
    description = "test: non-opt-in consumer"

    def __init__(self, node_id="", **kwargs):
        super().__init__(node_id=node_id)
        self.calls: list = []

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls.append(dict(inputs))
        return NodeResult(status=NodeStatus.SUCCESS, data={"value": "raw"})


@pytest.fixture(autouse=True)
def _register_nodes():
    for cls in (ProducerNode, ConsumerNode, PlainConsumerNode):
        NodeRegistry.register(cls, force=True)
    yield
    for cls in (ProducerNode, ConsumerNode, PlainConsumerNode):
        NodeRegistry._registry.pop(cls.name, None)


@pytest.mark.asyncio
async def test_low_confidence_triggers_reverify():
    producer = ProducerNode(node_id="p1", confidence=0.2)
    consumer = ConsumerNode(node_id="c1")
    wf = Workflow(name="wf710a")
    wf.add_node(producer)
    wf.add_node(consumer)
    wf.connect("p1", "c1")
    engine = WorkflowEngine()
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status.name == "SUCCESS"
    assert len(consumer.calls) == 1
    assert consumer.calls[0].get("_reverify") is True
    assert consumer.calls[0]["_upstream_confidence"] == pytest.approx(0.2)
    step = next(s for s in exec_result.steps if s.node_id == "c1")
    assert step.input_confidence == pytest.approx(0.2)
    assert step.reverified is True
    assert step.confidence == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_high_confidence_no_reverify():
    producer = ProducerNode(node_id="p1", confidence=0.9)
    consumer = ConsumerNode(node_id="c1")
    wf = Workflow(name="wf710b")
    wf.add_node(producer)
    wf.add_node(consumer)
    wf.connect("p1", "c1")
    engine = WorkflowEngine()
    await engine.execute(wf, initial_input={})
    assert len(consumer.calls) == 1
    assert "_reverify" not in consumer.calls[0]


@pytest.mark.asyncio
async def test_unknown_confidence_no_gate():
    producer = ProducerNode(node_id="p1", confidence=None)
    consumer = ConsumerNode(node_id="c1")
    wf = Workflow(name="wf710c")
    wf.add_node(producer)
    wf.add_node(consumer)
    wf.connect("p1", "c1")
    engine = WorkflowEngine()
    exec_result = await engine.execute(wf, initial_input={})
    step = next(s for s in exec_result.steps if s.node_id == "c1")
    assert step.input_confidence is None
    assert step.reverified is False
    assert len(consumer.calls) == 1


@pytest.mark.asyncio
async def test_non_optin_consumer_untouched():
    producer = ProducerNode(node_id="p1", confidence=0.1)
    consumer = PlainConsumerNode(node_id="c1")
    wf = Workflow(name="wf710d")
    wf.add_node(producer)
    wf.add_node(consumer)
    wf.connect("p1", "c1")
    engine = WorkflowEngine()
    exec_result = await engine.execute(wf, initial_input={})
    assert len(consumer.calls) == 1
    step = next(s for s in exec_result.steps if s.node_id == "c1")
    assert step.input_confidence == pytest.approx(0.1)
    assert step.reverified is False


def test_step_dict_fields_exposed():
    from fusion_cowork.engine.workflow import WorkflowStep

    s = WorkflowStep(node_id="n", node_name="n", node_display_name="n", status=NodeStatus.SUCCESS)
    s.confidence = 0.7
    s.input_confidence = 0.4
    s.reverified = True
    from fusion_cowork.server.web_api import RunRegistry

    d = RunRegistry._step_dict(s)
    assert d["confidence"] == pytest.approx(0.7)
    assert d["input_confidence"] == pytest.approx(0.4)
    assert d["reverified"] is True
