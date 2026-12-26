"""Issue #890: deck LLM calls must not be capped at the 120s default timeout.

Real research prompts on local GPU models (Qwen4-35B) take 90-150s per call;
three 120s timeouts exhaust the 180s deck phase budget. FusionMLXClient gets
a FUSION_MLX_TIMEOUT env override. Since issue #906 the studio adapter calls
the agent-studio role HTTP service, so the deck-grade ceiling applies to the
whole submit->result window: FUSION_DECK_ROLE_TIMEOUT (default 600s).
"""

from __future__ import annotations

from fusion_cowork.ai.mlx_client import FusionMLXClient
from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter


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


def test_deck_adapter_default_role_timeout_600(monkeypatch):
    monkeypatch.delenv("FUSION_DECK_ROLE_TIMEOUT", raising=False)
    monkeypatch.delenv("FUSION_MLX_TIMEOUT", raising=False)
    adapter = StudioHttpAdapter(base_url="http://test")
    assert adapter._role_timeout == 600.0


def test_deck_adapter_role_timeout_env_override(monkeypatch):
    monkeypatch.setenv("FUSION_DECK_ROLE_TIMEOUT", "900")
    adapter = StudioHttpAdapter(base_url="http://test")
    assert adapter._role_timeout == 900.0
