# issues #843/#844: deck pipeline LLM config failure modes.
# #843 — since issue #906 the studio adapter talks to the agent-studio role
# HTTP service and no longer builds a direct gateway client; the gateway-URL
# contract below now guards the env fallback used by other direct callers.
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

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _force_fallback_client(monkeypatch):
    from fusion_cowork.ai import mlx_client

    monkeypatch.setattr(mlx_client, "_HAS_FUSION_CORE", False)


def test_studio_adapter_has_no_direct_model_path():
    # issue #906: no direct model completion may remain in the studio adapter —
    # model calls live in agent-studio behind the role HTTP service.
    import inspect

    from fusion_cowork.deck_pipeline.adapters import studio_http

    source = inspect.getsource(studio_http)
    assert "FusionMLXClient" not in source
    assert "_RESEARCHER_SYSTEM" not in source
    assert "_EDITOR_SYSTEM" not in source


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
