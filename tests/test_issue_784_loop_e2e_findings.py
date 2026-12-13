"""issue #784: real-world E2E findings on the agent loop.

1. Models often end with REPLY instead of DONE — an identical consecutive
   REPLY is treated as DONE so the loop stops spinning to max_steps.
2. Gateways may answer 2xx with a plain-text error body (model allowlist /
   auth text) — the degraded error carries the likely cause instead of a bare
   JSONDecodeError."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from fusion_cowork.agent_loop.loop import DEFAULT_SYSTEM_PROMPT, AgentLoop


def _llm_resp(content):
    r = MagicMock()
    r.content = content
    return r


def _client(side_effects):
    client = MagicMock()
    client.chat = AsyncMock(side_effect=[_llm_resp(s) for s in side_effects])
    client.list_models = AsyncMock(return_value=[{"id": "m"}])
    return client


def test_repeated_identical_reply_treated_as_done():
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"RUN_NODE","node":"_mock_x","params":{},"message":"执行"}',
                '{"type":"REPLY","message":"健康后端 3 个: a, b, c"}',
                '{"type":"REPLY","message":"健康后端 3 个: a, b, c"}',
            ]
        ),
        model="m",
        max_steps=20,
    )
    result = asyncio.run(loop.run("检查健康"))
    assert result.completed is True  # spin guard closed the run
    assert result.degraded is False
    replies = [t for t in result.turns if t.action and t.action.type == "REPLY"]
    assert len(replies) == 2  # both replies recorded, then the loop ended


def test_different_replies_do_not_trigger_guard():
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"REPLY","message":"第一条"}',
                '{"type":"REPLY","message":"第二条"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=10,
    )
    result = asyncio.run(loop.run("聊两句"))
    assert result.completed is True
    replies = [t for t in result.turns if t.action and t.action.type == "REPLY"]
    assert len(replies) == 2  # guard never fired, DONE closed normally


def test_empty_reply_does_not_trigger_guard():
    # an empty message is a parse artifact, not a spin signal
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"REPLY","message":""}',
                '{"type":"REPLY","message":""}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=10,
    )
    result = asyncio.run(loop.run("空回复"))
    assert result.completed is True
    replies = [t for t in result.turns if t.action and t.action.type == "REPLY"]
    assert len(replies) == 2


def test_non_json_gateway_error_hint_in_degraded_error():
    client = MagicMock()
    client.chat = AsyncMock(side_effect=json.JSONDecodeError("Expecting value", "not json", 0))
    client.list_models = AsyncMock(return_value=[{"id": "m"}])
    loop = AgentLoop(mlx_client=client, model="m", max_steps=3)
    result = asyncio.run(loop.run("你好"))
    assert result.degraded is True
    assert "非 JSON" in result.error  # i18n: user-facing
    assert "allowlist" in result.error or "FUSION_CLIENT_KEY" in result.error


def test_generic_decision_error_keeps_message():
    client = MagicMock()
    client.chat = AsyncMock(side_effect=ConnectionError("no llm"))
    client.list_models = AsyncMock(return_value=[])
    loop = AgentLoop(mlx_client=client, model="m", max_steps=3)
    result = asyncio.run(loop.run("你好"))
    assert result.degraded is True
    assert "no llm" in result.error


def test_prompt_guides_done_over_reply():
    assert "DONE" in DEFAULT_SYSTEM_PROMPT
    assert "REPLY" in DEFAULT_SYSTEM_PROMPT
    assert "#784" in DEFAULT_SYSTEM_PROMPT  # traceable guidance


def test_guard_state_reset_between_runs():
    loop = AgentLoop(
        mlx_client=_client(
            [
                '{"type":"REPLY","message":"同一句"}',
                '{"type":"REPLY","message":"同一句"}',
                # run 2: first REPLY must NOT fire the guard (state reset), DONE closes
                '{"type":"REPLY","message":"同一句"}',
                '{"type":"DONE","message":"完成"}',
            ]
        ),
        model="m",
        max_steps=10,
    )
    first = asyncio.run(loop.run("第一轮"))
    assert first.completed is True
    second = asyncio.run(loop.run("第二轮"))
    assert second.completed is True
    assert not second.degraded
    # reset proven: run 2 closed via DONE (guard did not fire on its first REPLY)
    assert any(t.action and t.action.type == "DONE" for t in second.turns)
