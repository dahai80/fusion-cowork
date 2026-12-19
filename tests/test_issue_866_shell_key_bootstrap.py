"""issue #866/#867: module-key provisioning observability — operators must be able to tell, from logs
and /health, WHY the gateway upstream_token_file is missing instead of only seeing gateway-side 401s.

Offline: no network, no real gateway; the httpx client is a stub.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from fusion_cowork.server import shell_registry
from fusion_cowork.server.shell_registry import (
    _registry_loop_body,
    module_key_provisioning_health,
    registration_health,
)

MANIFEST = {"id": "fusion-cowork", "upstream": "http://127.0.0.1:11461"}


class _Resp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self.text = text
        self._payload = payload or {}

    def json(self):
        return self._payload


class _IssueClient:
    # Stub gateway: registration returns an issued raw_key exactly like fusion-gateway K1.
    def __init__(self, issued_key="fm-test-866"):
        self.issued_key = issued_key
        self.calls = 0

    async def post(self, url, **kw):
        self.calls += 1
        if url.endswith("/heartbeat"):
            return _Resp(200)
        return _Resp(200, payload={"raw_key": self.issued_key})


class _NoKeyClient:
    # Stub gateway that registers OK but issues no key (old gateway / static-key deployments).
    async def post(self, url, **kw):
        return _Resp(200)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_SHELL_GATEWAY_URL", "http://127.0.0.1:11432")
    monkeypatch.setenv("FUSION_ADMIN_KEY", "test-admin-key-866")
    monkeypatch.setattr(shell_registry, "MODULE_KEY_PATH", tmp_path / "web_module_key")
    shell_registry._REGISTRATION_STATE.update({"enabled": False, "registered": False, "gateway": "", "last_error": ""})
    return monkeypatch


async def _run_for(seconds, client, manifest=MANIFEST, interval=0.01):
    task = asyncio.create_task(_registry_loop_body(client, manifest, interval))
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class TestProvisioningHealth:
    def test_reports_not_provisioned_when_key_file_absent(self):
        health = module_key_provisioning_health()
        assert health["provisioned"] is False
        assert health["path"].endswith("web_module_key")

    async def test_reports_provisioned_after_issuance(self):
        await _run_for(0.05, _IssueClient())
        health = module_key_provisioning_health()
        assert health["provisioned"] is True
        # never leak the key material through the health surface
        assert "key" not in health
        assert "fm-test-866" not in str(health)

    def test_registration_health_includes_module_key_block(self):
        state = registration_health()
        assert "module_key" in state
        assert state["module_key"]["provisioned"] is False


class TestDisabledRegistrationWarns:
    def test_warns_when_disabled_and_key_absent(self, monkeypatch, caplog):
        monkeypatch.delenv("FUSION_SHELL_GATEWAY_URL", raising=False)
        with caplog.at_level(logging.WARNING, logger="fusion_cowork.server.shell_registry"):
            assert shell_registry.shell_registration_enabled() is False
        assert any("upstream_token_file" in r.message for r in caplog.records), [r.message for r in caplog.records]

    def test_no_warning_when_disabled_but_key_present(self, monkeypatch, caplog):
        monkeypatch.delenv("FUSION_SHELL_GATEWAY_URL", raising=False)
        shell_registry.MODULE_KEY_PATH.write_text("fm-existing\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="fusion_cowork.server.shell_registry"):
            assert shell_registry.shell_registration_enabled() is False
        assert not any("upstream_token_file" in r.message for r in caplog.records)


class TestRegisteredWithoutKey:
    async def test_registered_but_no_key_warns_with_bootstrap_hint(self, caplog):
        # Old gateway: registration 200 but no raw_key in the response — the token file is never
        # written, the gateway keeps skipping the route. The log must point at the runbook.
        with caplog.at_level(logging.WARNING, logger="fusion_cowork.server.shell_registry"):
            await _run_for(0.05, _NoKeyClient())
        assert any("upstream_token_file" in r.message for r in caplog.records), [r.message for r in caplog.records]


class TestHealthEndpoint:
    def test_health_includes_module_key_provisioning(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FUSION_SHELL_GATEWAY_URL", raising=False)
        from fastapi.testclient import TestClient

        from fusion_cowork.engine.workflow import WorkflowEngine
        from fusion_cowork.server import web_api

        monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-866")
        eng = WorkflowEngine()
        app = web_api.create_web_app(engine=eng, dist_dir=tmp_path / "no-dist", store_root=tmp_path / "store")
        with TestClient(app) as client:
            body = client.get("/health").json()
        assert body["shell_registration"]["module_key"]["provisioned"] is False
