# issues #843/#844: deck pipeline LLM config failure modes.
# #843 — StudioHttpAdapter._default_mlx_url default must target the gateway
# OpenAI surface (base URL without /v1 makes FusionMLXClient post to
# /chat/completions at the gateway root -> "no route" 404).
# #844 — silent-until-run-time gateway auth: start.sh doctor must flag a
# missing FUSION_CLIENT_KEY (outbound gateway key), and the chat() no-choices
# fallback must surface the auth hint instead of hiding it behind
# "模型响应无 choices".
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import httpx
import pytest

from fusion_cowork.ai.mlx_client import FusionMLXClient
from fusion_cowork.deck_pipeline.adapters.studio_http import _default_mlx_url

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _force_fallback_client(monkeypatch):
    from fusion_cowork.ai import mlx_client

    monkeypatch.setattr(mlx_client, "_HAS_FUSION_CORE", False)


def test_default_mlx_url_targets_gateway_v1(monkeypatch):
    monkeypatch.delenv("FUSION_MLX_URL", raising=False)
    assert _default_mlx_url() == "http://127.0.0.1:11432/v1"


def test_default_mlx_url_honors_env_verbatim(monkeypatch):
    monkeypatch.setenv("FUSION_MLX_URL", "http://gw.example:11432/v1/")
    assert _default_mlx_url() == "http://gw.example:11432/v1/"


def _client_with(responder) -> FusionMLXClient:
    client = FusionMLXClient(api_key="k")
    client._client = httpx.AsyncClient(
        base_url=client.base_url,
        timeout=5,
        transport=httpx.MockTransport(responder),
    )
    return client


def test_no_choices_missing_api_key_mentions_client_key():
    def responder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "Missing API key"})

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(_client_with(responder).chat("m", [{"role": "user", "content": "hi"}]))
    assert "FUSION_CLIENT_KEY" in str(exc_info.value)
    assert "Missing API key" in str(exc_info.value)


def test_no_choices_non_auth_error_unchanged():
    def responder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"detail": "model crashed"})

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(_client_with(responder).chat("m", [{"role": "user", "content": "hi"}]))
    assert "FUSION_CLIENT_KEY" not in str(exc_info.value)
    assert "model crashed" in str(exc_info.value)


def test_start_sh_doctor_checks_client_key():
    start_sh = (REPO_ROOT / "start.sh").read_text(encoding="utf-8")
    assert subprocess.run(["bash", "-n", str(REPO_ROOT / "start.sh")], check=True).returncode == 0
    assert "FUSION_CLIENT_KEY" in start_sh
