import asyncio

import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeConfig, NodeRegistry, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine


class FlakyNode(BaseNode):
    name = "flaky716"
    display_name = "Flaky"
    category = NodeCategory.LOGIC
    description = "test: raises non-retryable errors"

    def __init__(self, node_id="", config=None, **kwargs):
        super().__init__(node_id=node_id, config=config)
        self.calls = 0

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls += 1
        raise ValueError("deterministic schema mismatch")


class SlowRetryNode(BaseNode):
    name = "slowretry716"
    display_name = "SlowRetry"
    category = NodeCategory.LOGIC
    description = "test: fails twice then succeeds"

    def __init__(self, node_id="", config=None, **kwargs):
        super().__init__(node_id=node_id, config=config)
        self.calls = 0
        self.delays_seen: list = []

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls += 1
        if self.calls < 3:
            raise RuntimeError("transient")
        return NodeResult(status=NodeStatus.SUCCESS, data={"calls": self.calls})


@pytest.fixture(autouse=True)
def _register_nodes():
    NodeRegistry.register(FlakyNode, force=True)
    NodeRegistry.register(SlowRetryNode, force=True)
    yield
    NodeRegistry._registry.pop(FlakyNode.name, None)
    NodeRegistry._registry.pop(SlowRetryNode.name, None)


@pytest.mark.asyncio
async def test_non_retryable_error_invokes_once():
    node = FlakyNode(node_id="f1", config=NodeConfig(max_retries=5, non_retryable_errors=["ValueError"]))
    wf = Workflow(name="wf716a")
    wf.add_node(node)
    engine = WorkflowEngine()
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status.name == "FAILED"
    assert node.calls == 1
    step = exec_result.steps[-1]
    assert step.status == NodeStatus.FAILED
    assert "deterministic schema mismatch" in (step.error or "")


@pytest.mark.asyncio
async def test_retryable_error_still_retries():
    node = FlakyNode(node_id="f1", config=NodeConfig(max_retries=2))
    wf = Workflow(name="wf716b")
    wf.add_node(node)
    engine = WorkflowEngine()
    await engine.execute(wf, initial_input={})
    assert node.calls == 3


@pytest.mark.asyncio
async def test_non_retryable_matches_base_class():
    node = FlakyNode(node_id="f1", config=NodeConfig(max_retries=5, non_retryable_errors=["Exception"]))
    wf = Workflow(name="wf716c")
    wf.add_node(node)
    engine = WorkflowEngine()
    exec_result = await engine.execute(wf, initial_input={})
    assert exec_result.status.name == "FAILED"
    assert node.calls == 1


@pytest.mark.asyncio
async def test_jitter_zero_exact_delay(monkeypatch):
    delays = []

    async def fake_sleep(s):
        delays.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    node = SlowRetryNode(node_id="s1", config=NodeConfig(max_retries=5, retry_delay=2.0, retry_jitter=0))
    wf = Workflow(name="wf716d")
    wf.add_node(node)
    engine = WorkflowEngine()
    await engine.execute(wf, initial_input={})
    assert delays == [2.0, 2.0]


@pytest.mark.asyncio
async def test_jitter_bounds(monkeypatch):
    delays = []

    async def fake_sleep(s):
        delays.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    node = SlowRetryNode(node_id="s1", config=NodeConfig(max_retries=5, retry_delay=2.0, retry_jitter=0.2))
    wf = Workflow(name="wf716e")
    wf.add_node(node)
    engine = WorkflowEngine()
    await engine.execute(wf, initial_input={})
    assert len(delays) == 2
    for d in delays:
        assert 2.0 * 0.8 <= d <= 2.0 * 1.2


@pytest.mark.asyncio
async def test_env_kill_switch_forces_zero(monkeypatch):
    delays = []

    async def fake_sleep(s):
        delays.append(s)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setenv("FUSION_COWORK_RETRY_JITTER", "0")
    node = SlowRetryNode(node_id="s1", config=NodeConfig(max_retries=5, retry_delay=1.5, retry_jitter=0.9))
    wf = Workflow(name="wf716f")
    wf.add_node(node)
    engine = WorkflowEngine()
    await engine.execute(wf, initial_input={})
    assert delays == [1.5, 1.5]


def test_retry_sleep_helper_bounds():
    engine = WorkflowEngine()

    class _N:
        pass

    n = _N()
    n.config = NodeConfig(retry_delay=1.0, retry_jitter=0.2)
    for _ in range(50):
        d = engine._retry_sleep_seconds(n)
        assert 0.8 <= d <= 1.2
    n.config = NodeConfig(retry_delay=0.0, retry_jitter=0.2)
    assert engine._retry_sleep_seconds(n) == 0.0
