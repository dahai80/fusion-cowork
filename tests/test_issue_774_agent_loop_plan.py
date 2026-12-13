"""issue #774: agent_loop plan-first gate — PLAN action blocks node execution
until the user approves (or modifies) the plan via continue_after_plan().

Env contract: FUSION_COWORK_AGENT_PLAN=1 enables the gate (constructor
plan_mode= overrides for tests); FUSION_COWORK_AGENT_AUTOPLAN=1 records the
plan without pausing; absent env = old behavior (direct execution)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from fusion_cowork.agent_loop.loop import AgentLoop, _parse_action
from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node


def _llm_resp(content):
    r = MagicMock()
    r.content = content
    return r


@register_node
class _PlanProbeNode(BaseNode):
    name = "_plan_probe_774"
    display_name = "Plan Probe 774"
    # i18n: user-facing
    description = "测试用: 计划门探针节点"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True}, summary="ok")


_PLAN = (
    '{"type":"PLAN","message":"两步计划","steps":['  # i18n: user-facing
    '{"node":"_plan_probe_774","params":{},"why":"先探测"},'  # i18n: user-facing
    '{"node":"_plan_probe_774","params":{},"why":"再探测"}]}'  # i18n: user-facing
)


def _client(side_effects):
    client = MagicMock()
    client.chat = AsyncMock(side_effect=[_llm_resp(s) for s in side_effects])
    client.list_models = AsyncMock(return_value=[{"id": "m"}])
    return client


def test_parse_action_plan():
    a = _parse_action(_PLAN)
    assert a.type == "PLAN"
    assert len(a.steps) == 2
    assert a.steps[0]["node"] == "_plan_probe_774"


def test_parse_action_plan_bad_steps_dropped():
    a = _parse_action('{"type":"PLAN","steps":"nope","message":"x"}')  # i18n: user-facing
    assert a.type == "PLAN"
    assert a.steps == []


def test_parse_action_plan_filters_non_dict_steps():
    a = _parse_action('{"type":"PLAN","steps":[1,"x",{"node":"n"}],"message":""}')  # i18n: user-facing
    assert a.steps == [{"node": "n"}]


def test_plan_gate_blocks_run_node_then_pauses():
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"直接执行"}',  # i18n: user-facing
                _PLAN,
            ]
        ),
        model="m",
        max_steps=5,
        plan_mode=True,
    )
    result = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    assert result.plan_pending is True
    assert len(result.plan) == 2
    assert result.completed is False
    # nothing executed before approval
    assert not any(t.action and t.action.type == "RUN_NODE" for t in result.turns)


def test_continue_after_plan_approved_executes():
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                _PLAN,
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"按计划执行"}',  # i18n: user-facing
                '{"type":"DONE","message":"完成"}',  # i18n: user-facing
            ]
        ),
        model="m",
        max_steps=5,
        plan_mode=True,
    )
    first = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    assert first.plan_pending is True
    second = asyncio.run(loop.continue_after_plan(True))
    assert second.completed is True
    run_turns = [t for t in second.turns if t.action and t.action.type == "RUN_NODE"]
    assert len(run_turns) == 1
    assert run_turns[0].observation  # node really executed post-approval


def test_continue_after_plan_modified_steps_execute():
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                _PLAN,
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"执行"}',  # i18n: user-facing
                '{"type":"DONE","message":"完成"}',  # i18n: user-facing
            ]
        ),
        model="m",
        max_steps=5,
        plan_mode=True,
    )
    first = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    assert first.plan_pending is True
    modified = [{"node": "_plan_probe_774", "params": {}, "why": "用户改过的步骤"}]  # i18n: user-facing
    second = asyncio.run(loop.continue_after_plan(True, steps=modified))
    assert second.completed is True
    assert loop._plan == modified


def test_continue_after_plan_rejected_returns_to_planning():
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                _PLAN,
                _PLAN,
            ]
        ),
        model="m",
        max_steps=5,
        plan_mode=True,
    )
    first = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    assert first.plan_pending is True
    second = asyncio.run(loop.continue_after_plan(False))
    assert second.plan_pending is True
    assert second.completed is False
    assert not any(t.action and t.action.type == "RUN_NODE" for t in second.turns)


def test_autoplan_records_without_pause(monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_AGENT_AUTOPLAN", "1")
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                _PLAN,
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"执行"}',  # i18n: user-facing
                '{"type":"DONE","message":"完成"}',  # i18n: user-facing
            ]
        ),
        model="m",
        max_steps=5,
        plan_mode=True,
    )
    result = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    assert result.plan_pending is False
    assert result.completed is True
    assert len(result.plan) == 2


def test_plan_gate_off_by_default(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_AGENT_PLAN", raising=False)
    monkeypatch.delenv("FUSION_COWORK_AGENT_AUTOPLAN", raising=False)
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"直接执行"}',  # i18n: user-facing
                '{"type":"DONE","message":"完成"}',  # i18n: user-facing
            ]
        ),
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    # absent env = old behavior: node executes with no plan involved
    assert result.completed is True
    assert result.plan_pending is False
    assert result.plan == []
    assert any(t.action and t.action.type == "RUN_NODE" and t.observation for t in result.turns)


def test_plan_gate_degrades_open_after_two_nudges():
    # a stubborn model that never outputs PLAN must not deadlock the loop
    NodeRegistry.register(_PlanProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"1"}',  # i18n: user-facing
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"2"}',  # i18n: user-facing
                '{"type":"RUN_NODE","node":"_plan_probe_774","params":{},"message":"3"}',  # i18n: user-facing
                '{"type":"DONE","message":"完成"}',  # i18n: user-facing
            ]
        ),
        model="m",
        max_steps=8,
        plan_mode=True,
    )
    result = asyncio.run(loop.run("做任务"))  # i18n: user-facing
    assert result.completed is True
    run_turns = [t for t in result.turns if t.action and t.action.type == "RUN_NODE"]
    assert len(run_turns) == 1


def test_plan_prompt_suffix_appended_when_enabled():
    loop = AgentLoop(mlx_client=_client(["{}"]), model="m", plan_mode=True)
    assert '"type":"PLAN"' in loop._system_prompt
    loop_off = AgentLoop(mlx_client=_client(["{}"]), model="m", plan_mode=False)
    assert '"type":"PLAN"' not in loop_off._system_prompt
