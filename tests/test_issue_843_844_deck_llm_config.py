# issues #843/#844: deck pipeline LLM config failure modes (client-level).
# #906 removed the direct-MLX deck transport — the deck pipeline now goes
# through the agent-studio role service — so only the FusionMLXClient auth
# hint tests remain here.
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import httpx
import pytest

from fusion_cowork.ai.mlx_client import FusionMLXClient

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _force_fallback_client(monkeypatch):
    from fusion_cowork.ai import mlx_client

    monkeypatch.setattr(mlx_client, "_HAS_FUSION_CORE", False)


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
