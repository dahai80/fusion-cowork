# issue #984: the deck pipeline's office caller identity must be the
# run's end-user (tenant_id, owner_id) when the run carries one, so the
# deck is registered in office-api to the delivering user and the site
# session can download the artifact (site#262 binding contract). The
# static cowork-service identity stays the fallback for peer deployments
# without user context.
from __future__ import annotations

import base64
import json

import httpx
import pytest

from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter

SECRET = "k" * 64


def _caller_claims(header_value: str) -> dict:
    encoded = header_value.split(".")[0]
    padded = encoded + "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def _adapter(owner_id: str, tenant_id: str = "community") -> tuple[OfficeHttpAdapter, list[httpx.Request]]:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"deck_id": "dk-1", "revision": 1, "slides": []})

    adapter = OfficeHttpAdapter(
        base_url="http://office.test",
        trace_id="tr-984",
        transport=httpx.MockTransport(handler),
        tenant_id=tenant_id,
        owner_id=owner_id,
    )
    return adapter, captured


class TestRunScopedCallerIdentity:
    @pytest.mark.asyncio
    async def test_caller_claims_carry_run_user_identity(self, monkeypatch):
        monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", SECRET)
        adapter, captured = _adapter("usr_abc123")
        try:
            await adapter.compile_deck("job-1", {"slides": []})
        finally:
            await adapter.aclose()
        claims = _caller_claims(captured[0].headers["X-Fusion-Caller"])
        assert claims["tenant_id"] == "community"
        assert claims["owner_id"] == "usr_abc123"

    @pytest.mark.asyncio
    async def test_service_identity_fallback_without_run_owner(self, monkeypatch):
        monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", SECRET)
        monkeypatch.delenv("FUSION_OFFICE_TENANT_ID", raising=False)
        monkeypatch.delenv("FUSION_OFFICE_OWNER_ID", raising=False)
        adapter, captured = _adapter("")
        try:
            await adapter.compile_deck("job-1", {"slides": []})
        finally:
            await adapter.aclose()
        claims = _caller_claims(captured[0].headers["X-Fusion-Caller"])
        assert claims["tenant_id"] == "cowork"
        assert claims["owner_id"] == "cowork-service"

    @pytest.mark.asyncio
    async def test_no_header_without_hmac_key(self, monkeypatch):
        monkeypatch.delenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", raising=False)
        adapter, captured = _adapter("usr_abc123")
        try:
            await adapter.compile_deck("job-1", {"slides": []})
        finally:
            await adapter.aclose()
        assert "X-Fusion-Caller" not in captured[0].headers

    @pytest.mark.asyncio
    async def test_download_artifact_claims_carry_run_owner(self, monkeypatch):
        # positional-args bug: the adapter passed owner_id into _artifact's
        # job_id slot, so the download fell back to the service identity and
        # got 403 on the user-owned deck (run_41f1111ead5f deliver).
        monkeypatch.setenv("FUSION_OFFICE_IDENTITY_HMAC_KEY", SECRET)
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, content=b"PK\x03\x04artifact")

        adapter = OfficeHttpAdapter(
            base_url="http://office.test",
            trace_id="tr-984b",
            transport=httpx.MockTransport(handler),
            tenant_id="community",
            owner_id="usr_abc123",
        )
        try:
            await adapter.download_artifact("dk-1", revision=1)
        finally:
            await adapter.aclose()
        claims = _caller_claims(captured[0].headers["X-Fusion-Caller"])
        assert claims["owner_id"] == "usr_abc123"
        assert claims["tenant_id"] == "community"
