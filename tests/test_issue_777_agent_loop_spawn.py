"""issue #777: agent_loop SPAWN — parallel independent node tasks.

Covers: SPAWN parse, concurrent execution with labeled observations,
per-task failure isolation, concurrency cap (semaphore waves), plan-gate
covering SPAWN, and empty-tasks degrade to REPLY."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from fusion_cowork.agent_loop.loop import AgentLoop, _parse_action
from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node

_PROBE_CURRENT = 0
_PROBE_PEAK = 0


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
class _SlowProbeNode(BaseNode):
    name = "_spawn_probe_777"
    display_name = "Spawn Probe 777"
    # i18n: user-facing
    description = "测试用: 记录并发峰值的慢节点"

    async def execute(self, inputs):
        global _PROBE_CURRENT, _PROBE_PEAK
        _PROBE_CURRENT += 1
        _PROBE_PEAK = max(_PROBE_PEAK, _PROBE_CURRENT)
        await asyncio.sleep(0.05)
        _PROBE_CURRENT -= 1
        tag = str(self.config.params.get("tag", ""))
        return NodeResult(status=NodeStatus.SUCCESS, data={"tag": tag}, summary=f"done {tag}")


def _spawn_json(n, node="_spawn_probe_777"):
    tasks = [{"node": node, "params": {"tag": str(i)}, "label": f"t{i}"} for i in range(n)]
    return json.dumps({"type": "SPAWN", "tasks": tasks, "message": "并行执行"}, ensure_ascii=False)


def test_parse_action_spawn():
    a = _parse_action(_spawn_json(2))
    assert a.type == "SPAWN"
    assert len(a.tasks) == 2
    assert a.tasks[0]["node"] == "_spawn_probe_777"


def test_parse_action_spawn_bad_tasks_dropped():
    a = _parse_action('{"type":"SPAWN","tasks":"nope","message":"x"}')  # i18n: user-facing
    assert a.type == "SPAWN"
    assert a.tasks == []
    b = _parse_action('{"type":"SPAWN","tasks":[1,{"node":"n"}],"message":""}')  # i18n: user-facing
    assert b.tasks == [{"node": "n"}]


def test_spawn_runs_tasks_and_feeds_observations():
    NodeRegistry.register(_SlowProbeNode)
    loop = AgentLoop(mlx_client=_client([_spawn_json(3), '{"type":"DONE","message":"完成"}']), model="m", max_steps=5)
    result = asyncio.run(loop.run("并行跑三个"))  # i18n: user-facing
    assert result.completed is True
    spawn_turns = [t for t in result.turns if t.action and t.action.type == "SPAWN"]
    assert len(spawn_turns) == 1
    obs = json.loads(spawn_turns[0].observation)
    assert obs["cap"] == 4
    assert len(obs["tasks"]) == 3
    tags = {json.loads(t["observation"])["data"]["tag"] for t in obs["tasks"]}
    assert tags == {"0", "1", "2"}


def test_spawn_isolates_task_failures():
    NodeRegistry.register(_SlowProbeNode)
    tasks = [
        {"node": "_spawn_probe_777", "params": {"tag": "ok"}},
        {"node": "_no_such_node_777", "params": {}},
        {"node": "_spawn_probe_777", "params": {"tag": "ok2"}},
    ]
    spawn = json.dumps({"type": "SPAWN", "tasks": tasks, "message": "带失败"}, ensure_ascii=False)
    loop = AgentLoop(mlx_client=_client([spawn, '{"type":"DONE","message":"完成"}']), model="m", max_steps=5)
    result = asyncio.run(loop.run("并行带失败"))  # i18n: user-facing
    assert result.completed is True
    obs = json.loads(next(t for t in result.turns if t.action and t.action.type == "SPAWN").observation)
    assert len(obs["tasks"]) == 3
    ok_observations = [t["observation"] for t in obs["tasks"] if "node" in t and t["node"] == "_spawn_probe_777"]
    assert len(ok_observations) == 2
    failed = [t for t in obs["tasks"] if t.get("node") == "_no_such_node_777"]
    assert failed and "不存在" in failed[0]["observation"]  # i18n: user-facing


def test_spawn_concurrency_cap_semaphore():
    global _PROBE_PEAK
    _PROBE_PEAK = 0
    NodeRegistry.register(_SlowProbeNode)
    loop = AgentLoop(mlx_client=_client([_spawn_json(6), '{"type":"DONE","message":"完成"}']), model="m", max_steps=5)
    loop._spawn_concurrency_cap = lambda: 2  # pin the cap
    result = asyncio.run(loop.run("六个任务两路"))  # i18n: user-facing
    assert result.completed is True
    assert _PROBE_PEAK <= 2, f"concurrency peak {_PROBE_PEAK} exceeded cap 2"


def test_spawn_cap_env_default(monkeypatch):
    loop = AgentLoop(mlx_client=_client(["{}"]), model="m")
    assert loop._spawn_concurrency_cap() == 4
    monkeypatch.setenv("FUSION_COWORK_AGENT_SPAWN_CAP", "7")
    assert loop._spawn_concurrency_cap() == 7
    monkeypatch.setenv("FUSION_COWORK_AGENT_SPAWN_CAP", "bogus")
    assert loop._spawn_concurrency_cap() == 4
    monkeypatch.setenv("FUSION_COWORK_AGENT_SPAWN_CAP", "0")
    assert loop._spawn_concurrency_cap() == 1


def test_spawn_gated_by_plan_first():
    NodeRegistry.register(_SlowProbeNode)
    plan = '{"type":"PLAN","message":"计划","steps":[{"node":"_spawn_probe_777","params":{},"why":"探"}]}'  # i18n: user-facing
    loop = AgentLoop(
        mlx_client=_client([_spawn_json(1), plan, _spawn_json(1), '{"type":"DONE","message":"完成"}']),
        model="m",
        max_steps=8,
        plan_mode=True,
    )
    first = asyncio.run(loop.run("并行任务"))  # i18n: user-facing
    # SPAWN must not execute before the plan is approved
    assert first.plan_pending is True
    assert not any(t.action and t.action.type == "SPAWN" for t in first.turns)
    second = asyncio.run(loop.continue_after_plan(True))
    assert second.completed is True
    assert any(t.action and t.action.type == "SPAWN" and t.observation for t in second.turns)


def test_spawn_empty_tasks_degrades_without_execution():
    NodeRegistry.register(_SlowProbeNode)
    loop = AgentLoop(
        mlx_client=_client(
            ['{"type":"SPAWN","tasks":[],"message":"空"}', '{"type":"DONE","message":"完成"}']
        ),  # i18n: user-facing
        model="m",
        max_steps=5,
    )
    result = asyncio.run(loop.run("空并行"))  # i18n: user-facing
    assert result.completed is True
    assert not any(t.action and t.action.type == "SPAWN" and t.observation for t in result.turns)
