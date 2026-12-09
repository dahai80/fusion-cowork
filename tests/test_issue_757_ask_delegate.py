# issue #757: unified Ask/Delegate surface — one entry whose router picks cowork DAG vs studio agent.
# Contract:
# - POST /api/ai/ask-delegate route=auto (default): usable cowork generation → route="cowork" with the
#   issue-#148 auto/plan triage; unusable generation (502 / no nodes) falls back to the studio agent.
# - route=cowork keeps the honest 502 on generation failure; route=studio skips generation entirely.
# - Studio fallback without FUSION_AGENT_STUDIO_DEFAULT_GRAPH → 502 studio_not_configured; studio run
#   failure → 502 studio_run_failed; success → route="studio" with status/summary/result.
# - chat-delegate behavior is preserved through the shared helpers (auto run / plan, missing prompt 400).

from __future__ import annotations

import httpx
import pytest

STATIC_KEY = "fc-web-test-757"


def _patch_studio_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    orig_init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = transport
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine import WorkflowEngine
    from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus, register_node
    from fusion_cowork.server import web_api

    saved = NodeRegistry.snapshot()
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)

    @register_node
    class MockEcho757(BaseNode):
        name = "mock_echo_757"
        display_name = "回显757"  # i18n: user-facing
        category = NodeCategory.TOOL

        async def execute(self, params):
            return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True}, summary="echo ok")

    if NodeRegistry.get("studio_run") is None:
        from fusion_cowork.nodes.ecosystem.studio_node import StudioRunNode

        NodeRegistry.register(StudioRunNode)

    web_api._WEB_DIR = tmp_path / "web"
    workflow_stub = {
        "name": "委托计划",  # i18n: user-facing
        "description": "desc",
        "nodes": [{"id": "n1", "name": "mock_echo_757", "config": {"label": "回显"}}],  # i18n: user-facing
        "edges": [],
    }

    class _NL:
        def __init__(self, fail=False):
            self.fail = fail

        async def generate(self, prompt, context=None):
            if self.fail:
                raise RuntimeError("no plan for you")
            return {**workflow_stub}

    gen = _NL()
    app = web_api.create_web_app(
        engine=WorkflowEngine(),
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        nl_generator=gen,
    )
    yield TestClient(app), gen
    NodeRegistry.restore(saved)


def _auth():
    return {"Authorization": f"Bearer {STATIC_KEY}", "x-api-key": STATIC_KEY}


class TestAskDelegateCoworkRoute:
    def test_usable_generation_routes_cowork(self, client):
        tc, _ = client
        resp = tc.post("/api/ai/ask-delegate", headers=_auth(), json={"prompt": "做个回显"})  # i18n: user-facing
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["route"] == "cowork"
        assert body["mode"] == "auto"
        assert body["run_id"]
        assert body["plan"]["steps"][0]["display"] == "回显757"  # i18n: user-facing

    def test_missing_prompt_400(self, client):
        tc, _ = client
        resp = tc.post("/api/ai/ask-delegate", headers=_auth(), json={"prompt": "  "})
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "bad_request"

    def test_invalid_route_hint_400(self, client):
        tc, _ = client
        resp = tc.post("/api/ai/ask-delegate", headers=_auth(), json={"prompt": "x", "route": "chatgpt"})
        assert resp.status_code == 400


class TestAskDelegateStudioFallback:
    def test_generation_failure_falls_back_to_studio(self, client, monkeypatch):
        tc, gen = client
        monkeypatch.setenv("FUSION_AGENT_STUDIO_DEFAULT_GRAPH", "graph-757")
        _patch_studio_transport(
            monkeypatch,
            lambda req: httpx.Response(200, json={"status": "completed", "events": [{"type": "step"}]}),
        )
        gen.fail = True
        resp = tc.post("/api/ai/ask-delegate", headers=_auth(), json={"prompt": "帮我写份报告"})  # i18n: user-facing
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["route"] == "studio"
        assert body["studio"]["status"] == "completed"
        assert body["studio"]["result"] == {"status": "completed", "events": [{"type": "step"}]}

    def test_forced_studio_skips_generation(self, client, monkeypatch):
        tc, gen = client
        monkeypatch.setenv("FUSION_AGENT_STUDIO_DEFAULT_GRAPH", "graph-757")
        _patch_studio_transport(
            monkeypatch,
            lambda req: httpx.Response(200, json={"status": "completed", "events": []}),
        )
        gen.fail = True  # would raise if consulted
        resp = tc.post(
            "/api/ai/ask-delegate",
            headers=_auth(),
            json={"prompt": "x", "route": "studio"},  # i18n: user-facing
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["route"] == "studio"

    def test_route_cowork_keeps_502_on_generation_failure(self, client, monkeypatch):
        tc, gen = client
        monkeypatch.setenv("FUSION_AGENT_STUDIO_DEFAULT_GRAPH", "graph-757")
        gen.fail = True
        resp = tc.post(
            "/api/ai/ask-delegate",
            headers=_auth(),
            json={"prompt": "x", "route": "cowork"},  # i18n: user-facing
        )
        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "upstream_error"

    def test_studio_unconfigured_502(self, client, monkeypatch):
        tc, gen = client
        monkeypatch.delenv("FUSION_AGENT_STUDIO_DEFAULT_GRAPH", raising=False)
        gen.fail = True
        resp = tc.post("/api/ai/ask-delegate", headers=_auth(), json={"prompt": "x"})
        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "studio_not_configured"

    def test_studio_run_failure_502(self, client, monkeypatch):
        tc, gen = client
        monkeypatch.setenv("FUSION_AGENT_STUDIO_DEFAULT_GRAPH", "graph-757")
        _patch_studio_transport(
            monkeypatch,
            lambda req: httpx.Response(200, json={"status": "failed", "events": []}),
        )
        gen.fail = True
        resp = tc.post("/api/ai/ask-delegate", headers=_auth(), json={"prompt": "x"})
        assert resp.status_code == 502
        assert resp.json()["detail"]["code"] == "studio_run_failed"


class TestChatDelegateRegression:
    def test_chat_delegate_still_auto_runs(self, client):
        tc, _ = client
        resp = tc.post("/api/ai/chat-delegate", headers=_auth(), json={"prompt": "做个回显"})  # i18n: user-facing
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["mode"] == "auto"
        assert body["plan"]["steps"][0]["display"] == "回显757"  # i18n: user-facing

    def test_chat_delegate_generation_failure_502(self, client, monkeypatch):
        tc, gen = client
        gen.fail = True
        resp = tc.post("/api/ai/chat-delegate", headers=_auth(), json={"prompt": "x"})
        assert resp.status_code == 502
