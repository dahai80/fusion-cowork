"""Issue #890: deck LLM calls must not be capped at the 120s default timeout.

Real research prompts on local GPU models (Qwen4-35B) take 90-150s per call;
three 120s timeouts exhaust the 180s deck phase budget. FusionMLXClient gets
a FUSION_MLX_TIMEOUT env override, and StudioHttpAdapter passes a deck-grade
timeout (FUSION_DECK_LLM_TIMEOUT, default 600s).
"""

from __future__ import annotations

import asyncio

import httpx

from fusion_cowork.ai.mlx_client import FusionMLXClient


def test_client_timeout_env_override(monkeypatch):
    monkeypatch.setenv("FUSION_MLX_TIMEOUT", "300")
    client = FusionMLXClient(base_url="http://test/v1", api_key="k-890")
    assert client.timeout == 300.0


def test_client_timeout_explicit_arg_beats_env(monkeypatch):
    monkeypatch.setenv("FUSION_MLX_TIMEOUT", "300")
    client = FusionMLXClient(base_url="http://test/v1", api_key="k-890", timeout=45.0)
    assert client.timeout == 45.0


def test_client_timeout_default_without_env(monkeypatch):
    monkeypatch.delenv("FUSION_MLX_TIMEOUT", raising=False)
    client = FusionMLXClient(base_url="http://test/v1", api_key="k-890")
    assert client.timeout == 120.0


def test_client_timeout_invalid_env_falls_back(monkeypatch):
    monkeypatch.setenv("FUSION_MLX_TIMEOUT", "not-a-number")
    client = FusionMLXClient(base_url="http://test/v1", api_key="k-890")
    assert client.timeout == 120.0


def test_role_adapter_wall_time_env_override(monkeypatch):
    # issue #906: the adapter is submit/poll over the studio role service; the
    # deck-grade budget became a total wall-time bound (FUSION_STUDIO_ROLE_TIMEOUT).
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioRoleAdapter

    monkeypatch.delenv("FUSION_STUDIO_ROLE_TIMEOUT", raising=False)
    adapter = StudioRoleAdapter(base_url="http://studio.test", http_client=httpx.AsyncClient())
    assert adapter._poll_timeout == 900.0
    asyncio.run(adapter.aclose())

    monkeypatch.setenv("FUSION_STUDIO_ROLE_TIMEOUT", "1200")
    adapter = StudioRoleAdapter(base_url="http://studio.test", http_client=httpx.AsyncClient())
    assert adapter._poll_timeout == 1200.0
    asyncio.run(adapter.aclose())
