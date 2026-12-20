# issue #881: heartbeat 403 heartbeat_forbidden (credential-level rejection) must
# trigger re-registration exactly like the 401 path — generic 403 must not.

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import pytest

from fusion_cowork.server import shell_registry
from fusion_cowork.server.shell_registry import load_module_key


@pytest.fixture(autouse=True)
def _key_path(tmp_path, monkeypatch):
    monkeypatch.setattr(shell_registry, "MODULE_KEY_PATH", tmp_path / "web_module_key")
    yield


def _response(status_code=200, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    payload = payload if payload is not None else {}
    resp.text = json.dumps(payload)
    resp.json = lambda: payload
    return resp


def _write_manifest(path, pages):
    path.write_text(
        json.dumps({"id": "fusion-cowork", "upstream": "http://127.0.0.1:11461", "pages": pages}, ensure_ascii=False),
        encoding="utf-8",
    )


async def _drive(client, manifest, seconds=0.2):
    task = asyncio.create_task(shell_registry._registry_loop_body(client, manifest, interval=0.02))
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _heartbeats(calls):
    return [c for c in calls if "/heartbeat" in c["url"]]


@pytest.fixture
def manifest_env(tmp_path, monkeypatch):
    path = tmp_path / "manifest.json"
    monkeypatch.setenv("FUSION_SHELL_GATEWAY_URL", "http://gw")
    monkeypatch.setenv("FUSION_ADMIN_KEY", "admin-secret-881")
    monkeypatch.setenv("FUSION_SHELL_MANIFEST", str(path))
    _write_manifest(path, [{"route": "/workflows"}])
    return path


async def test_heartbeat_403_forbidden_reregisters_and_persists_fresh_key(manifest_env):
    class _ForbiddenClient:
        def __init__(self):
            self.calls = []
            self._beats = 0

        async def post(self, url, json=None, headers=None):
            self.calls.append({"url": url, "json": json, "headers": headers})
            if "/heartbeat" in url:
                self._beats += 1
                if self._beats == 1:
                    return _response(
                        403,
                        {"code": "heartbeat_forbidden", "message": "heartbeat requires the module service key"},
                    )
                return _response(200, {})
            return _response(200, {"module_key": "fm-fresh-881"})

    from fusion_cowork.server.shell_registry import save_module_key

    save_module_key("fm-stale-881")
    client = _ForbiddenClient()
    manifest = shell_registry.load_manifest()
    await _drive(client, manifest, seconds=0.15)
    urls = [c["url"] for c in client.calls]
    assert "/heartbeat" in urls[1]
    assert urls[2].endswith("/shell/manifests"), "403 heartbeat_forbidden must re-register"
    assert client.calls[2]["headers"]["Authorization"] == "Bearer admin-secret-881"
    assert load_module_key() == "fm-fresh-881", "freshly issued key must be persisted"
    later_beats = _heartbeats(client.calls)[1:]
    assert later_beats, "heartbeats must resume after re-registration"
    assert later_beats[0]["headers"]["Authorization"] == "Bearer fm-fresh-881"


async def test_generic_403_does_not_reregister(manifest_env):
    class _ScopeDeniedClient:
        def __init__(self):
            self.calls = []
            self._beats = 0

        async def post(self, url, json=None, headers=None):
            self.calls.append({"url": url, "json": json, "headers": headers})
            if "/heartbeat" in url:
                self._beats += 1
                if self._beats == 1:
                    return _response(403, {"code": "scope_denied", "message": "not allowed"})
                return _response(200, {})
            return _response(200, {})

    from fusion_cowork.server.shell_registry import save_module_key

    save_module_key("fm-key-881")
    client = _ScopeDeniedClient()
    manifest = shell_registry.load_manifest()
    await _drive(client, manifest, seconds=0.15)
    register_calls = [c for c in client.calls if c["url"].endswith("/shell/manifests")]
    assert len(register_calls) == 1, "generic 403 must not loop re-registration"
