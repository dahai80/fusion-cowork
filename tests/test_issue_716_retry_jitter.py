"""issue #716: non-retryable error classes + jittered retry delay in the node retry loop."""

from __future__ import annotations

import asyncio
import json

import pytest

import fusion_cowork.engine.workflow as wf_mod
from fusion_cowork.engine.node import (
    BaseNode,
    NodeCategory,
    NodeConfig,
    NodeRegistry,
    NodeResult,
    NodeStatus,
    register_node,
)
from fusion_cowork.engine.workflow import (
    Workflow,
    WorkflowEngine,
    _is_non_retryable_error,
    _jittered_retry_delay,
)


class _SleepRecorder:
    # Replaces asyncio.sleep during a test: records each requested delay, no real waiting
    def __init__(self):
        self.delays = []

    async def __call__(self, delay):
        self.delays.append(delay)


class _ValidationErr(ValueError):
    pass


@register_node
class _RaiseNode716(BaseNode):
    name = "raise_node_716"
    display_name = "Raise 716"
    category = NodeCategory.TOOL
    # i18n: user-facing
    description = "测试用: 每次执行抛出 self.exc 指定的异常"
    icon = "💥"
    default_label = "Raise 716"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exc: BaseException = RuntimeError("boom")
        self.calls = 0

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls += 1
        raise self.exc


@register_node
class _FlakyNode716(BaseNode):
    name = "flaky_node_716"
    display_name = "Flaky 716"
    category = NodeCategory.TOOL
    # i18n: user-facing
    description = "测试用: 前 fail_times 次抛异常, 之后成功"
    icon = "🎲"
    default_label = "Flaky 716"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_times = 0
        self.calls = 0

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(f"transient-{self.calls}")
        return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True}, summary="ok")


@register_node
class _BizFailNode716(BaseNode):
    name = "biz_fail_node_716"
    display_name = "BizFail 716"
    category = NodeCategory.TOOL
    # i18n: user-facing
    description = "测试用: 业务 FAILED 直到重试耗尽"
    icon = "📉"
    default_label = "BizFail 716"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = 0

    async def execute(self, inputs: dict) -> NodeResult:
        self.calls += 1
        # i18n: user-facing
        return NodeResult(status=NodeStatus.FAILED, error=f"业务失败-{self.calls}")


_NODE_CLASSES = {
    "raise_node_716": _RaiseNode716,
    "flaky_node_716": _FlakyNode716,
    "biz_fail_node_716": _BizFailNode716,
}


def _wf(node_name: str, config: NodeConfig):
    wf = Workflow(name="wf-716")
    node = NodeRegistry.create(node_name)
    if node is None:
        # CI pytest-split shards can purge the registry (direct _registry
        # restore in some fixtures) between collection and test — the class
        # object is still importable here, so construct directly.
        node = _NODE_CLASSES[node_name]()
    node.config = config
    wf.add_node(node)
    return wf, node


class TestNonRetryableErrors:
    async def test_exact_class_name_stops_retry(self):
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.0, non_retryable_errors=["ValueError"])
        wf, node = _wf("raise_node_716", config)
        node.exc = ValueError("deterministic")
        execution = await eng.execute(wf, execution_id="run-716-a")
        assert node.calls == 1
        assert execution.status.value == "failed"

    async def test_base_class_name_matches_via_mro(self):
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.0, non_retryable_errors=["ValueError"])
        wf, node = _wf("raise_node_716", config)
        node.exc = _ValidationErr("subclass")
        execution = await eng.execute(wf, execution_id="run-716-b")
        assert node.calls == 1
        assert execution.status.value == "failed"

    async def test_unlisted_error_class_still_retries(self):
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.0, non_retryable_errors=["KeyError"])
        wf, node = _wf("raise_node_716", config)
        node.exc = ValueError("not listed")
        await eng.execute(wf, execution_id="run-716-c")
        assert node.calls == 4

    async def test_empty_list_preserves_default_retry(self):
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.0)
        wf, node = _wf("raise_node_716", config)
        node.exc = ValueError("default behavior")
        await eng.execute(wf, execution_id="run-716-d")
        assert node.calls == 4

    def test_helper_matches_mro_names(self):
        assert _is_non_retryable_error(_ValidationErr("x"), ["ValueError"]) is True
        assert _is_non_retryable_error(ValueError("x"), ["_ValidationErr"]) is False
        assert _is_non_retryable_error(ValueError("x"), []) is False
        assert _is_non_retryable_error(KeyError("x"), ["Exception"]) is True


class TestJitteredDelay:
    async def test_delays_within_jitter_bounds(self, monkeypatch):
        rec = _SleepRecorder()
        monkeypatch.setattr(asyncio, "sleep", rec)
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.1, retry_jitter=0.5)
        wf, node = _wf("raise_node_716", config)
        node.exc = RuntimeError("transient")
        await eng.execute(wf, execution_id="run-716-e")
        assert len(rec.delays) == 3
        for d in rec.delays:
            assert 0.05 <= d <= 0.15

    async def test_zero_jitter_exact_delay(self, monkeypatch):
        rec = _SleepRecorder()
        monkeypatch.setattr(asyncio, "sleep", rec)
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.1, retry_jitter=0.0)
        wf, node = _wf("raise_node_716", config)
        node.exc = RuntimeError("transient")
        await eng.execute(wf, execution_id="run-716-f")
        assert rec.delays == [0.1, 0.1, 0.1]

    async def test_env_kill_switch_forces_zero(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_RETRY_JITTER", "0")
        rec = _SleepRecorder()
        monkeypatch.setattr(asyncio, "sleep", rec)
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.1, retry_jitter=0.5)
        wf, node = _wf("raise_node_716", config)
        node.exc = RuntimeError("transient")
        await eng.execute(wf, execution_id="run-716-g")
        assert rec.delays == [0.1, 0.1, 0.1]

    async def test_default_config_transient_error_retries(self, monkeypatch):
        rec = _SleepRecorder()
        monkeypatch.setattr(asyncio, "sleep", rec)
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=3, retry_delay=0.05)
        wf, node = _wf("flaky_node_716", config)
        node.fail_times = 3
        execution = await eng.execute(wf, execution_id="run-716-h")
        assert node.calls == 4
        assert execution.status.value == "success"
        assert len(rec.delays) == 3
        for d in rec.delays:
            assert 0.0375 <= d <= 0.0625

    async def test_business_failure_path_also_jittered(self, monkeypatch):
        rec = _SleepRecorder()
        monkeypatch.setattr(asyncio, "sleep", rec)
        eng = WorkflowEngine()
        config = NodeConfig(max_retries=2, retry_delay=0.1, retry_jitter=0.5, retry_on_business_failure=True)
        wf, node = _wf("biz_fail_node_716", config)
        execution = await eng.execute(wf, execution_id="run-716-i")
        assert node.calls == 3
        assert execution.status.value == "failed"
        assert len(rec.delays) == 2
        for d in rec.delays:
            assert 0.05 <= d <= 0.15

    def test_delay_helper_clamps(self):
        assert _jittered_retry_delay(0.0, 0.5) == 0.0
        assert _jittered_retry_delay(-1.0, 0.5) == 0.0
        assert _jittered_retry_delay(0.1, 0.0) == 0.1
        assert _jittered_retry_delay(0.1, -3.0) == 0.1
        for _ in range(20):
            assert 0.0 <= _jittered_retry_delay(0.1, 2.0) <= 0.2


class TestConfigSerialization:
    def test_roundtrip_preserves_new_fields(self):
        node = _wf(
            "raise_node_716",
            NodeConfig(
                max_retries=2, retry_delay=0.5, retry_jitter=0.3, non_retryable_errors=["ValueError", "TimeoutError"]
            ),
        )[1]
        data = node.to_dict()
        assert data["config"]["retry_jitter"] == 0.3
        assert data["config"]["non_retryable_errors"] == ["ValueError", "TimeoutError"]
        restored = type(node).from_dict(json.loads(json.dumps(data)))
        assert restored.config.retry_jitter == 0.3
        assert restored.config.non_retryable_errors == ["ValueError", "TimeoutError"]

    def test_from_dict_defaults(self):
        node = type(_wf("raise_node_716", NodeConfig())[1]).from_dict({"name": "raise_node_716", "config": {}})
        assert node.config.retry_jitter == 0.2
        assert node.config.non_retryable_errors == []


class TestEnvOverrideParsing:
    def test_invalid_env_value_ignored(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_RETRY_JITTER", "not-a-float")
        assert wf_mod._env_retry_jitter_override() is None

    def test_valid_env_value_parsed(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_RETRY_JITTER", "0.7")
        assert wf_mod._env_retry_jitter_override() == pytest.approx(0.7)

    def test_env_absent_returns_none(self, monkeypatch):
        monkeypatch.delenv("FUSION_COWORK_RETRY_JITTER", raising=False)
        assert wf_mod._env_retry_jitter_override() is None
