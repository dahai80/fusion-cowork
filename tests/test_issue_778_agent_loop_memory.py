"""issue #778: agent_loop cross-run memory via fusion-memory.

Covers: opt-in gate (FUSION_COWORK_AGENT_MEMORY=1), run-start recall
injection as a system message, DONE-time interaction write-back mapped
onto the fm-core contract, and full silent degradation (bridge None,
retrieve failure, commit failure)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from fusion_cowork.agent_loop.loop import AgentLoop
from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.memory_bridge import MemoryBridge as _RealBridge


def _real_memory_bridge():
    return _RealBridge


def _llm_resp(content):
    r = MagicMock()
    r.content = content
    return r


def _client(side_effects):
    client = MagicMock()
    client.chat = AsyncMock(side_effect=[_llm_resp(s) for s in side_effects])
    client.list_models = AsyncMock(return_value=[{"id": "m"}])
    return client


@register_node
class _MemProbeNode(BaseNode):
    name = "_mem_probe_778"
    display_name = "Memory Probe 778"
    # i18n: user-facing
    description = "测试用: 记忆注入探针"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={}, summary="ok")


class _FakeBridge:
    """Stands in for MemoryBridge; records calls, behavior switchable."""

    retrieve_result: str | None = "以前整理过下载目录"
    retrieve_error: Exception | None = None
    commit_error: Exception | None = None
    instances: list = []

    def __init__(self):
        self.retrieve_calls = []
        self.write_back_calls = []
        _FakeBridge.instances.append(self)

    @classmethod
    def from_env(cls):
        return cls()

    # reuse the real contract builder — the fake only fakes transport
    build_interaction = staticmethod(_real_memory_bridge().build_interaction)

    async def retrieve_context(self, query, top_k=3, token_budget=1024):
        self.retrieve_calls.append(query)
        if _FakeBridge.retrieve_error:
            raise _FakeBridge.retrieve_error
        return _FakeBridge.retrieve_result

    async def write_back(self, interaction):
        self.write_back_calls.append(interaction)
        if _FakeBridge.commit_error:
            raise _FakeBridge.commit_error
        return ["mem-1"]


@pytest.fixture
def fake_bridge(monkeypatch):
    _FakeBridge.instances = []
    _FakeBridge.retrieve_result = "以前整理过下载目录"
    _FakeBridge.retrieve_error = None
    _FakeBridge.commit_error = None
    original_from_env = _FakeBridge.from_env
    try:
        from fusion_cowork import memory_bridge as mb

        monkeypatch.setattr(mb, "MemoryBridge", _FakeBridge)
        yield _FakeBridge
    finally:
        _FakeBridge.from_env = original_from_env


def _run_done(loop):
    return asyncio.run(loop.run("帮我整理下载目录"))  # i18n: user-facing


def test_memory_disabled_by_default(fake_bridge, monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_AGENT_MEMORY", raising=False)
    NodeRegistry.register(_MemProbeNode)
    loop = AgentLoop(mlx_client=_client(['{"type":"DONE","message":"完成"}']), model="m")  # i18n: user-facing
    result = _run_done(loop)
    assert result.completed is True
    assert fake_bridge.instances == []  # bridge never constructed
    assert not any("[记忆参考]" in m["content"] for m in loop._messages)  # i18n: user-facing


def test_memory_injected_at_run_start(fake_bridge, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_AGENT_MEMORY", "1")
    NodeRegistry.register(_MemProbeNode)
    loop = AgentLoop(mlx_client=_client(['{"type":"DONE","message":"完成"}']), model="m")  # i18n: user-facing
    result = _run_done(loop)
    assert result.completed is True
    bridge = fake_bridge.instances[0]
    assert bridge.retrieve_calls == ["帮我整理下载目录"]  # i18n: user-facing
    memory_msgs = [
        m for m in loop._messages if m["role"] == "system" and "[记忆参考]" in m["content"]
    ]  # i18n: user-facing
    assert len(memory_msgs) == 1
    assert "以前整理过下载目录" in memory_msgs[0]["content"]


def test_memory_commit_at_done(fake_bridge, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_AGENT_MEMORY", "1")
    NodeRegistry.register(_MemProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"RUN_NODE","node":"_mem_probe_778","params":{},"message":"执行"}',  # i18n: user-facing
                '{"type":"DONE","message":"整理完成"}',  # i18n: user-facing
            ]
        ),
        model="m",
    )
    result = _run_done(loop)
    assert result.completed is True
    bridge = fake_bridge.instances[-1]  # commit constructs its own bridge instance
    assert len(fake_bridge.instances) == 2
    assert len(bridge.write_back_calls) == 1
    interaction = bridge.write_back_calls[0]
    assert interaction["session_id"].startswith("agent_loop_")
    turn = interaction["turns"][0]
    assert turn["user_message"].startswith("Agent Loop: 帮我整理")  # i18n: user-facing
    tool_names = interaction["metadata"]["tool_names"]
    assert tool_names == ["_mem_probe_778"]  # execution turns mapped onto the contract


def test_memory_bridge_none_degrades(fake_bridge, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_AGENT_MEMORY", "1")
    fake_bridge.from_env = classmethod(lambda cls: None)
    NodeRegistry.register(_MemProbeNode)
    loop = AgentLoop(mlx_client=_client(['{"type":"DONE","message":"完成"}']), model="m")  # i18n: user-facing
    result = _run_done(loop)
    assert result.completed is True
    assert not any("[记忆参考]" in m["content"] for m in loop._messages)  # i18n: user-facing


def test_memory_retrieve_failure_degrades(fake_bridge, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_AGENT_MEMORY", "1")
    fake_bridge.retrieve_error = ConnectionError("fm-server down")
    NodeRegistry.register(_MemProbeNode)
    loop = AgentLoop(mlx_client=_client(['{"type":"DONE","message":"完成"}']), model="m")  # i18n: user-facing
    result = _run_done(loop)
    assert result.completed is True
    assert not any("[记忆参考]" in m["content"] for m in loop._messages)  # i18n: user-facing


def test_memory_commit_failure_does_not_break_run(fake_bridge, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_AGENT_MEMORY", "1")
    fake_bridge.commit_error = ConnectionError("fm-server down")
    NodeRegistry.register(_MemProbeNode)
    loop = AgentLoop(mlx_client=_client(['{"type":"DONE","message":"完成"}']), model="m")  # i18n: user-facing
    result = _run_done(loop)
    assert result.completed is True  # commit failure never marks the run failed
