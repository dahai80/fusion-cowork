"""issue #769: claude_dispatch token budget — env override mirrors the timeout one.

Real delivery sessions routinely exceed the 200k default token budget (observed:
529,555 tokens in 986s on a modest feature dispatch), and unlike the wall-clock
cap there was no env override — the only lever was editing the workflow template.
FUSION_COWORK_CLAUDE_DISPATCH_MAX_TOKENS now mirrors FUSION_COWORK_CLAUDE_DISPATCH_TIMEOUT:
params.max_tokens wins, env var next, 200000 last.
"""

import os

import pytest

from tests.test_issue_308_claude_dispatch import _OK_RESULT, _fake_claude, _node


@pytest.mark.asyncio
async def test_env_override_caps_budget(tmp_path, monkeypatch):
    # params omit max_tokens, env sets a tight cap — the fake session reports
    # more tokens than the cap, so the budget guard must trip (failed, not success).
    monkeypatch.setenv("FUSION_COWORK_CLAUDE_DISPATCH_MAX_TOKENS", "100")
    binp = _fake_claude(tmp_path, [f"echo '{_OK_RESULT}'"])
    node = _node(tmp_path, binp)
    node.config.params.pop("max_tokens")
    res = await node.execute({})
    assert res.status.value == "failed"
    assert "token" in res.error.lower()


@pytest.mark.asyncio
async def test_params_win_over_env(tmp_path, monkeypatch):
    # Explicit params.max_tokens (workflow template value) must take precedence
    # over the env fallback.
    monkeypatch.setenv("FUSION_COWORK_CLAUDE_DISPATCH_MAX_TOKENS", "100")
    binp = _fake_claude(tmp_path, [f"echo '{_OK_RESULT}'"])
    res = await _node(tmp_path, binp, max_tokens=200000).execute({})
    assert res.status.value == "success", res.error


@pytest.mark.asyncio
async def test_default_without_env_unchanged(tmp_path, monkeypatch):
    # No env, no params — the 200000 default keeps current behavior (session
    # result within budget succeeds).
    monkeypatch.delenv("FUSION_COWORK_CLAUDE_DISPATCH_MAX_TOKENS", raising=False)
    binp = _fake_claude(tmp_path, [f"echo '{_OK_RESULT}'"])
    node = _node(tmp_path, binp)
    node.config.params.pop("max_tokens")
    res = await node.execute({})
    assert res.status.value == "success", res.error
