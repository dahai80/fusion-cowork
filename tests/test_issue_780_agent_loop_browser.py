"""issue #780: agent_loop USE_BROWSER — one browser step per action via the
CDP nodes, mutating steps auto-attach a fresh page snapshot (snapshot→act
loop). The verb→node mapping is monkeypatched to mock nodes; contract is
identical to the real cdp_navigate/cdp_snapshot/cdp_click pair (navigate
mutates, snapshot reads)."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

import fusion_cowork.agent_loop.loop as loop_mod
from fusion_cowork.agent_loop.loop import AgentLoop, _parse_action
from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node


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
class _MockNavNode(BaseNode):
    name = "_cdp_nav_780"
    display_name = "Mock CDP Navigate"
    # i18n: user-facing
    description = "测试用: 模拟 cdp_navigate"

    async def execute(self, inputs):
        url = self.config.params.get("url", "")
        if not url:
            return NodeResult(status=NodeStatus.FAILED, error="未指定 url")
        return NodeResult(status=NodeStatus.SUCCESS, data={"frame_id": "f1"}, summary=f"navigated {url}")


@register_node
class _MockSnapNode(BaseNode):
    name = "_cdp_snap_780"
    display_name = "Mock CDP Snapshot"
    # i18n: user-facing
    description = "测试用: 模拟 cdp_snapshot"

    async def execute(self, inputs):
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"tree": [{"role": "heading", "name": "示例标题"}]},
            summary="tree ok",
        )


@register_node
class _MockClickNode(BaseNode):
    name = "_cdp_click_780"
    display_name = "Mock CDP Click"
    # i18n: user-facing
    description = "测试用: 模拟 cdp_click"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"clicked": True}, summary="clicked")


@pytest.fixture
def browser_mapping(monkeypatch):
    monkeypatch.setattr(
        loop_mod,
        "BROWSER_STEP_NODES",
        {"navigate": "_cdp_nav_780", "snapshot": "_cdp_snap_780", "click": "_cdp_click_780"},
    )
    monkeypatch.setattr(loop_mod, "BROWSER_MUTATING_STEPS", frozenset({"navigate", "click"}))
    for cls in (_MockNavNode, _MockSnapNode, _MockClickNode):
        NodeRegistry.register(cls)


def test_parse_action_use_browser():
    a = _parse_action('{"type":"USE_BROWSER","params":{"action":"navigate","url":"https://x"},"message":"打开"}')
    assert a.type == "USE_BROWSER"
    assert a.params["action"] == "navigate"
    assert a.params["url"] == "https://x"


def test_browser_navigate_attaches_page_state(browser_mapping):
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"USE_BROWSER","params":{"action":"navigate","url":"https://example.com"},"message":"打开页面"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("打开 example.com"))
    assert result.completed is True
    turn = next(t for t in result.turns if t.action and t.action.type == "USE_BROWSER")
    obs = json.loads(turn.observation)
    assert obs["status"] == "success"
    assert obs["page_state"]["status"] == "success"  # auto-snapshot attached
    assert obs["page_state"]["data"]["tree"][0]["name"] == "示例标题"


def test_browser_readonly_step_has_no_snapshot(browser_mapping):
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"USE_BROWSER","params":{"action":"snapshot"},"message":"看页面"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("看下当前页面"))
    turn = next(t for t in result.turns if t.action and t.action.type == "USE_BROWSER")
    obs = json.loads(turn.observation)
    assert obs["status"] == "success"
    assert "page_state" not in obs


def test_browser_unknown_verb_honest_error(browser_mapping):
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"USE_BROWSER","params":{"action":"teleport"},"message":"?"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("瞬移"))
    turn = next(t for t in result.turns if t.action and t.action.type == "USE_BROWSER")
    obs = json.loads(turn.observation)
    assert "未知浏览器动作" in obs["error"]  # i18n: user-facing
    assert "navigate" in obs["error"]  # available verbs listed
    assert result.completed is True  # loop continues after the honest error


def test_browser_missing_node_honest_error(browser_mapping, monkeypatch):
    # verb mapped but the node class was never registered (CDP env absent)
    monkeypatch.setattr(loop_mod, "BROWSER_STEP_NODES", {"navigate": "_cdp_unregistered_780"})
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"USE_BROWSER","params":{"action":"navigate","url":"https://x"},"message":"?"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("打开页面"))
    turn = next(t for t in result.turns if t.action and t.action.type == "USE_BROWSER")
    obs = json.loads(turn.observation)
    assert "浏览器节点未注册" in obs["error"]  # i18n: user-facing
    assert result.completed is True


def test_browser_mutating_failure_skips_snapshot(browser_mapping):
    loop = AgentLoop(
        mlx_client=_client(
            [
                # navigate without url → node FAILED → no auto-snapshot
                '{"type":"USE_BROWSER","params":{"action":"navigate"},"message":"无url"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("失败导航"))
    turn = next(t for t in result.turns if t.action and t.action.type == "USE_BROWSER")
    obs = json.loads(turn.observation)
    assert obs["status"] == "failed"
    assert "page_state" not in obs


def test_browser_gated_by_plan_first(browser_mapping):
    plan = '{"type":"PLAN","message":"计划","steps":[{"node":"_cdp_nav_780","params":{},"why":"导航"}]}'
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"USE_BROWSER","params":{"action":"navigate","url":"https://x"},"message":"提前执行?"}',
                plan,
                '{"type":"USE_BROWSER","params":{"action":"navigate","url":"https://x"},"message":"打开"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=8,
        plan_mode=True,
    )
    first = asyncio.run(loop.run("上网任务"))
    assert first.plan_pending is True
    assert not any(t.action and t.action.type == "USE_BROWSER" and t.observation for t in first.turns)
    second = asyncio.run(loop.continue_after_plan(True))
    assert second.completed is True
    assert any(t.action and t.action.type == "USE_BROWSER" and t.observation for t in second.turns)
