# issue #916: the factory ring live-mode evidence sink targets the fusion-evidence
# loopback HTTP plane (POST /v1/evidence/append, port 11523 registered in
# ~/fusion/architecture/port-registry.yaml). That plane requires
# `Authorization: Bearer <token>` (same shared secret as the UDS surface, 0600
# token file) and loopback calls must not honor system proxies (macOS httpx
# trust_env 502 issue). These tests pin the cowork client side of the contract.

from __future__ import annotations

import json

import httpx
import pytest

from fusion_cowork.nodes.factory.factory_nodes import _record_evidence

_real_async_client = httpx.AsyncClient


def _stage_event():
    return {"kind": "factory.stage", "facts": {"ref": "p1", "stage": "scout", "ok": True}}


class _CaptureTransport(httpx.AsyncBaseTransport):
    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    async def handle_async_request(self, request):
        body = json.loads(request.content)
        self.requests.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        return httpx.Response(self.reply[0], json=self.reply[1], request=request)


@pytest.fixture
def _clean_env(monkeypatch):
    for key in ("FUSION_EVIDENCE_TOKEN", "FUSION_EVIDENCE_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)


async def test_bearer_token_from_env(_clean_env, monkeypatch):
    transport = _CaptureTransport((200, {"event_id": "ev1", "chain_hash": "h1"}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _real_async_client(**{**kw, "transport": transport}))
    monkeypatch.setenv("FUSION_EVIDENCE_TOKEN", "secret-1")
    result = await _record_evidence(_stage_event(), "", "http://127.0.0.1:11523")
    assert result["sink"] == "fusion-evidence"
    assert result["event_id"] == "ev1"
    assert result["chain_hash"] == "h1"
    assert transport.requests[0]["url"] == "http://127.0.0.1:11523/v1/evidence/append"
    assert transport.requests[0]["headers"]["authorization"] == "Bearer secret-1"
    assert transport.requests[0]["body"]["kind"] == "factory.stage"
    assert transport.requests[0]["body"]["facts"] == {"ref": "p1", "stage": "scout", "ok": True}


async def test_bearer_token_from_token_file(_clean_env, monkeypatch, tmp_path):
    transport = _CaptureTransport((200, {"event_id": "ev2", "chain_hash": "h2"}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _real_async_client(**{**kw, "transport": transport}))
    token_file = tmp_path / "evidence.token"
    token_file.write_text("secret-file\n", encoding="utf-8")
    monkeypatch.setenv("FUSION_EVIDENCE_TOKEN_FILE", str(token_file))
    result = await _record_evidence(_stage_event(), "", "http://127.0.0.1:11523")
    assert result["event_id"] == "ev2"
    assert transport.requests[0]["headers"]["authorization"] == "Bearer secret-file"


async def test_missing_token_fails_visibly(_clean_env):
    with pytest.raises(RuntimeError) as exc:
        await _record_evidence(_stage_event(), "", "http://127.0.0.1:11523")
    assert "FUSION_EVIDENCE_TOKEN" in str(exc.value)


async def test_http_error_propagates(_clean_env, monkeypatch):
    transport = _CaptureTransport((401, {"error": "unauthorized"}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _real_async_client(**{**kw, "transport": transport}))
    monkeypatch.setenv("FUSION_EVIDENCE_TOKEN", "wrong")
    with pytest.raises(httpx.HTTPStatusError):
        await _record_evidence(_stage_event(), "", "http://127.0.0.1:11523")


async def test_fixture_mode_unchanged(_clean_env, tmp_path):
    result = await _record_evidence(_stage_event(), str(tmp_path), "")
    assert result["sink"] == "jsonl"
    assert (tmp_path / "evidence.jsonl").exists()
