# issue #870: deck office-api adapter stamps X-Fusion-Caller HMAC caller identity
# (fusion-office#143 contract). Absent key = old behavior (no header) for
# pre-#143 office-api deployments; present key = every deck route call signed.

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from fusion_cowork.deck_pipeline.adapters import office_http

_KEY = "k" * 48


def _verify(header: str, secret: str) -> dict:
    encoded, supplied = header.split(".", 1)
    expected = hmac.new(secret.encode(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    assert hmac.compare_digest(supplied, expected), "signature mismatch"
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def test_headers_absent_key_no_caller(monkeypatch):
    monkeypatch.delenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", raising=False)
    headers = office_http._headers("trace-1")
    assert headers == {"x-trace-id": "trace-1"}
    assert "X-Fusion-Caller" not in headers


def test_headers_with_key_signs_caller(monkeypatch):
    monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", _KEY)
    monkeypatch.setenv("FUSION_OFFICE_TENANT_ID", "tenant-a")
    monkeypatch.setenv("FUSION_OFFICE_OWNER_ID", "owner-b")
    headers = office_http._headers("trace-2")
    assert headers["x-trace-id"] == "trace-2"
    claims = _verify(headers["X-Fusion-Caller"], _KEY)
    assert claims["tenant_id"] == "tenant-a"
    assert claims["owner_id"] == "owner-b"
    assert claims["role"] == "editor"
    assert claims["exp"] > int(time.time())


def test_headers_default_identity(monkeypatch):
    monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", _KEY)
    monkeypatch.delenv("FUSION_OFFICE_TENANT_ID", raising=False)
    monkeypatch.delenv("FUSION_OFFICE_OWNER_ID", raising=False)
    headers = office_http._headers("")
    claims = _verify(headers["X-Fusion-Caller"], _KEY)
    assert claims["tenant_id"] == "cowork"
    assert claims["owner_id"] == "cowork-service"


def test_headers_short_key_no_caller(monkeypatch):
    monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", "short")
    headers = office_http._headers("t")
    assert "X-Fusion-Caller" not in headers


@pytest.mark.asyncio
async def test_compile_stamps_header(monkeypatch):
    monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", _KEY)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["caller"] = request.headers.get("x-fusion-caller", "")
        return httpx.Response(200, json={"deck_id": "d1", "revision": 1})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await office_http._compile(client, "http://office", {"slides": []}, False, "trace-x")
    claims = _verify(seen["caller"], _KEY)
    assert claims["tenant_id"] == "cowork"


@pytest.mark.asyncio
async def test_compile_absent_key_no_header(monkeypatch):
    monkeypatch.delenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", raising=False)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["caller"] = request.headers.get("x-fusion-caller", "")
        return httpx.Response(200, json={"deck_id": "d1"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await office_http._compile(client, "http://office", {"slides": []}, False, "trace-y")
    assert seen["caller"] == ""


def test_deck_node_headers_helper(monkeypatch):
    from fusion_cowork.nodes.office import deck_nodes

    monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", _KEY)
    headers = deck_nodes._deck_headers()
    claims = _verify(headers["X-Fusion-Caller"], _KEY)
    assert claims["owner_id"] == "cowork-service"
    monkeypatch.delenv("FUSION_OFFICE_IDENTITY_HMAC_KEY")
    assert deck_nodes._deck_headers() == {}
