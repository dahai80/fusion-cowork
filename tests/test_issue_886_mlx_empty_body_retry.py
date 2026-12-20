"""Issue #886: FusionMLXClient.chat must retry when the gateway returns a 200 with an empty/non-JSON body.

A backend connection dropped mid-proxy surfaces as HTTP 200 + empty body;
``resp.json()`` raises JSONDecodeError, which fusion-core with_retry does not
treat as transient (its RETRY_EXCEPTIONS cover connect/timeout only). The
client must re-attempt the POST before giving up.
"""

from __future__ import annotations

import httpx
import pytest

import fusion_cowork.ai.mlx_client as mlx_mod
from fusion_cowork.ai.mlx_client import FusionMLXClient


def _ok_body() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "ok-886"}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 5},
        },
        request=httpx.Request("POST", "http://test/v1/chat/completions"),
    )


def _empty_ok() -> httpx.Response:
    return httpx.Response(200, content=b"", request=httpx.Request("POST", "http://test/v1/chat/completions"))


@pytest.mark.asyncio
async def test_core_path_empty_body_200_retries(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _empty_ok() if calls["n"] == 1 else _ok_body()

    transport = httpx.MockTransport(handler)
    pooled = httpx.AsyncClient(transport=transport, base_url="http://test/v1")

    def fake_get_async_client(base_url, timeout=0, headers=None):
        return pooled

    async def fake_with_retry(fn, **kwargs):
        return await fn()

    monkeypatch.setattr(mlx_mod, "_HAS_FUSION_CORE", True)
    monkeypatch.setattr(mlx_mod, "_get_async_client", fake_get_async_client)
    monkeypatch.setattr(mlx_mod, "_with_retry", fake_with_retry)

    client = FusionMLXClient(base_url="http://test/v1", api_key="k-886")
    resp = await client.chat("m-886", [{"role": "user", "content": "hi"}])
    await client.close()
    await pooled.aclose()
    assert resp.content == "ok-886"
    assert calls["n"] == 2, f"expected 1 retry after empty-body 200, got {calls['n']} calls"


@pytest.mark.asyncio
async def test_core_path_empty_body_exhausts_raises(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _empty_ok()

    transport = httpx.MockTransport(handler)
    pooled = httpx.AsyncClient(transport=transport, base_url="http://test/v1")

    def fake_get_async_client(base_url, timeout=0, headers=None):
        return pooled

    async def fake_with_retry(fn, **kwargs):
        return await fn()

    monkeypatch.setattr(mlx_mod, "_HAS_FUSION_CORE", True)
    monkeypatch.setattr(mlx_mod, "_get_async_client", fake_get_async_client)
    monkeypatch.setattr(mlx_mod, "_with_retry", fake_with_retry)

    client = FusionMLXClient(base_url="http://test/v1", api_key="k-886")
    with pytest.raises(ValueError):
        await client.chat("m-886", [{"role": "user", "content": "hi"}])
    await client.close()
    await pooled.aclose()
    assert calls["n"] == 2, f"expected exactly one parse retry, got {calls['n']} calls"


@pytest.mark.asyncio
async def test_fallback_path_empty_body_200_retries(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _empty_ok() if calls["n"] == 1 else _ok_body()

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(mlx_mod, "_HAS_FUSION_CORE", False)

    client = FusionMLXClient(base_url="http://test/v1", api_key="k-886", retry_delay=0.0)
    client._client = httpx.AsyncClient(transport=transport, base_url="http://test/v1")
    resp = await client.chat("m-886", [{"role": "user", "content": "hi"}])
    await client.close()
    assert resp.content == "ok-886"
    assert calls["n"] == 2
