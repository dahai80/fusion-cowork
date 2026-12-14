# issue #763: direct-source lead execution leg — office-GUI leads no longer park
# forever at normalized/drafted/matched.
# Contract:
# - POST /api/demand/leads auto-executes direct leads: response carries run_id
#   + auto_executed, lead status running. FUSION_COWORK_DEMAND_AUTO_EXECUTE=0
#   parks again. Executor failure leaves the lead approved with execute_error.
# - Model auth rejection (401/403 from the model host) hard-fails: lead status
#   blocked + discard_reason=model_auth_error, intake answers 502 model_auth_error.
# - POST /api/demand/leads/{id}/execute runs a parked direct lead on demand;
#   unknown lead 404, non-direct 409 invalid_source, blocked statuses 409,
#   already-bound run 409 already_running.
# - execute_lead: auto-approve (pick a + deterministic draft_final) then run
#   + run_id binding; build_lead_workflow: slides vs document detection.

from __future__ import annotations

import asyncio

import httpx
import pytest

STATIC_KEY = "fc-web-test-763"


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine import PermissionManager, WorkflowEngine
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)
    db_path = str(tmp_path / "demand.db")
    eng = WorkflowEngine(permission_manager=PermissionManager())
    app = web_api.create_web_app(
        engine=eng,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
        demand_db_path=db_path,
        demand_catalog_path=str(tmp_path / "catalog.json"),
    )
    with TestClient(app) as tc:
        yield tc, db_path, monkeypatch


def _auth():
    return {"Authorization": f"Bearer {STATIC_KEY}"}


def _patch_classify(monkeypatch, error=None):
    from fusion_cowork.demand import classify as cls

    async def _fake(lead, client=None, model=""):
        if error is not None:
            raise error
        return {
            "matched": True,
            "matched_capabilities": ["document-generation"],
            "match_score": 0.8,
            "match_reason": "ok",
            "price_cny": 100,
            "status": "matched",
        }

    monkeypatch.setattr(cls, "classify_lead", _fake)


def _patch_execute(monkeypatch, run_id="run_763abc", error=None):
    from fusion_cowork.demand import execute as exe

    calls = []

    async def _fake(lead, runs, store):
        calls.append({"lead_id": lead.get("id"), "source": lead.get("source")})
        if error is not None:
            raise error
        return run_id

    monkeypatch.setattr(exe, "execute_lead", _fake)
    return calls


def _ingest(tc, external_id="task-1", title="做一份产品介绍幻灯片"):
    body = {
        "source": "direct",
        "external_id": external_id,
        "title": title,
        "description": "web 游戏风格的产品介绍, 包含三个章节",
        "skills": ["slides"],
        "client_meta": {"origin": "office-gui"},
    }
    return tc.post("/api/demand/leads", headers=_auth(), json=body)


def _insert_lead(db_path, fields):
    from fusion_cowork.demand.store import LeadStore

    async def _run():
        store = LeadStore(db_path)
        await store.connect()
        try:
            return await store.insert_lead(fields)
        finally:
            await store.close()

    return asyncio.run(_run())


def _update_lead(db_path, lead_id, fields):
    from fusion_cowork.demand.store import LeadStore

    async def _run():
        store = LeadStore(db_path)
        await store.connect()
        try:
            await store.update_lead(lead_id, fields)
        finally:
            await store.close()

    asyncio.run(_run())


class TestAutoExecute:
    def test_direct_lead_auto_executes_and_binds_run(self, api, monkeypatch):
        tc, _, monkeypatch = api
        _patch_classify(monkeypatch)
        calls = _patch_execute(monkeypatch)
        resp = _ingest(tc)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["auto_executed"] is True
        assert body["status"] == "running"
        assert body["run_id"] == "run_763abc"
        assert calls == [{"lead_id": body["lead_id"], "source": "direct"}]
        # run_id persistence belongs to execute_lead (unit-tested below); the
        # route contract is the response fields + the executor call

    def test_auto_execute_disabled_parks_lead(self, api, monkeypatch):
        tc, _, monkeypatch = api
        monkeypatch.setenv("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "0")
        _patch_classify(monkeypatch)
        resp = _ingest(tc)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert "auto_executed" not in body
        assert "run_id" not in body
        assert body["status"] == "matched"

    def test_executor_failure_leads_approved_not_silent(self, api, monkeypatch):
        tc, _, monkeypatch = api
        _patch_classify(monkeypatch)
        _patch_execute(monkeypatch, error=RuntimeError("office-api down"))
        resp = _ingest(tc)
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["auto_executed"] is False
        assert "office-api down" in body["execute_error"]


class TestModelAuthHardFail:
    def test_auth_rejection_blocks_lead_and_502s(self, api, monkeypatch):
        from fusion_cowork.demand.draft import ModelAuthError

        tc, _, monkeypatch = api
        _patch_classify(monkeypatch, error=ModelAuthError("model host auth failed: HTTP 401 from http://x/v1"))
        resp = _ingest(tc)
        assert resp.status_code == 502, resp.text
        assert resp.json()["detail"]["code"] == "model_auth_error"
        detail = tc.get("/api/demand/leads/1", headers=_auth()).json()
        assert detail["status"] == "blocked"
        assert "model_auth_error" in detail["discard_reason"]

    def test_cloud_client_raises_model_auth_on_401(self, monkeypatch):
        from fusion_cowork.demand.draft import CloudGLMClient, ModelAuthError

        transport = httpx.MockTransport(lambda req: httpx.Response(401, json={"error": "bad key"}))
        orig_init = httpx.AsyncClient.__init__

        def patched_init(self, *args, **kwargs):
            kwargs["transport"] = transport
            orig_init(self, *args, **kwargs)

        monkeypatch.setenv("FUSION_GLM_API_KEY", "k763")
        monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)

        async def _run():
            client = CloudGLMClient()
            try:
                await client.chat("glm-5", [{"role": "user", "content": "hi"}])
            finally:
                await client.close()

        with pytest.raises(ModelAuthError):
            asyncio.run(_run())


class TestManualExecuteRoute:
    def test_execute_parked_direct_lead(self, api, monkeypatch):
        tc, _, monkeypatch = api
        monkeypatch.setenv("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "0")
        _patch_classify(monkeypatch)
        created = _ingest(tc).json()
        calls = _patch_execute(monkeypatch)
        resp = tc.post(f"/api/demand/leads/{created['lead_id']}/execute", headers=_auth())
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == created["lead_id"]
        assert calls[0]["source"] == "direct"

    def test_execute_unknown_lead_404(self, api, monkeypatch):
        tc, _, monkeypatch = api
        _patch_execute(monkeypatch)
        resp = tc.post("/api/demand/leads/999/execute", headers=_auth())
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "not_found"

    def test_execute_twice_409(self, api, monkeypatch):
        tc, db_path, monkeypatch = api
        monkeypatch.setenv("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "0")
        _patch_classify(monkeypatch)
        created = _ingest(tc).json()
        _patch_execute(monkeypatch)
        from fusion_cowork.server import web_api

        _update_lead(db_path, created["lead_id"], {"run_id": "run_bound763"})
        monkeypatch.setattr(web_api.RunRegistry, "get", lambda self, rid: {"run_id": rid})
        resp = tc.post(f"/api/demand/leads/{created['lead_id']}/execute", headers=_auth())
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "already_running"

    def test_execute_blocked_lead_409(self, api, monkeypatch):
        tc, db_path, monkeypatch = api
        _patch_execute(monkeypatch)
        lead_id = _insert_lead(
            db_path,
            {
                "message_id": "direct-blk",
                "source": "direct",
                "external_id": "blk-1",
                "title": "t",
                "description": "d",
                "status": "blocked",
            },
        )
        resp = tc.post(f"/api/demand/leads/{lead_id}/execute", headers=_auth())
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "invalid_status"

    def test_lead_run_surface_after_execute(self, api, monkeypatch):
        tc, db_path, monkeypatch = api
        monkeypatch.setenv("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "0")
        _patch_classify(monkeypatch)
        created = _ingest(tc).json()
        _patch_execute(monkeypatch)
        tc.post(f"/api/demand/leads/{created['lead_id']}/execute", headers=_auth())
        from fusion_cowork.server import web_api

        _update_lead(db_path, created["lead_id"], {"run_id": "run_surf763"})
        monkeypatch.setattr(web_api.RunRegistry, "get", lambda self, rid: {"run_id": rid, "status": "running"})
        resp = tc.get(f"/api/demand/leads/{created['lead_id']}/run", headers=_auth())
        assert resp.status_code == 200, resp.text
        assert resp.json()["run_id"] == "run_surf763"


class TestExecuteLeadUnit:
    def test_auto_approve_then_run_binding(self, monkeypatch):
        from fusion_cowork.demand.execute import execute_lead

        class _FakeStore:
            def __init__(self):
                self.updates = []

            async def update_lead(self, lead_id, fields):
                self.updates.append((lead_id, fields))

        class _FakeRuns:
            def __init__(self):
                self.started = []

            def start(self, workflow_def, **kwargs):
                self.started.append({"workflow_def": workflow_def, **kwargs})
                return {"run_id": "run_unit763", "status": "running"}

        store, runs = _FakeStore(), _FakeRuns()
        lead = {"id": 5, "source": "direct", "title": "季度总结文档", "description": "整理要点", "skills": []}
        run_id = asyncio.run(execute_lead(lead, runs, store))
        assert run_id == "run_unit763"
        first = store.updates[0][1]
        assert first["status"] == "approved"
        assert first["draft_pick"] == "a"
        assert "# 季度总结文档" in first["draft_final"]
        started = runs.started[0]
        assert started["source"] == "demand"
        assert started["memory"] is False
        assert started["workflow_def"]["nodes"][0]["name"] == "demand_compose"
        assert started["workflow_def"]["nodes"][1]["name"] == "office_document"
        assert store.updates[1] == (5, {"run_id": "run_unit763", "status": "running"})

    def test_draft_final_reused_over_regenerated_markdown(self, monkeypatch):
        from fusion_cowork.demand.execute import execute_lead

        class _FakeStore:
            async def update_lead(self, lead_id, fields):
                pass

        class _FakeRuns:
            def start(self, workflow_def, **kwargs):
                self.wf = workflow_def
                return {"run_id": "r"}

        runs = _FakeRuns()
        lead = {
            "id": 6,
            "title": "t",
            "description": "",
            "skills": [],
            "status": "drafted",
            "draft_final": "# Final draft body",
        }
        asyncio.run(execute_lead(lead, runs, _FakeStore()))
        # draft_final rides the compose node as a preset ONLY for human-gated
        # drafts (lead parked at drafted by the review gate) — no LLM call
        assert "# Final draft body" in runs.wf["nodes"][0]["config"]["params"]["preset_markdown"]

    def test_auto_draft_final_does_not_preset_compose(self):
        # the auto draft leg also writes draft_final — honoring it skipped
        # composition entirely (lead 18, 2026-12-14: deck echoed the request)
        from fusion_cowork.demand.execute import execute_lead

        class _FakeStore:
            async def update_lead(self, lead_id, fields):
                pass

        class _FakeRuns:
            def start(self, workflow_def, **kwargs):
                self.wf = workflow_def
                return {"run_id": "r"}

        runs = _FakeRuns()
        lead = {
            "id": 9,
            "title": "t",
            "description": "real request",
            "skills": [],
            "status": "matched",
            "draft_final": "# auto draft echo",
        }
        asyncio.run(execute_lead(lead, runs, _FakeStore()))
        assert "preset_markdown" not in runs.wf["nodes"][0]["config"]["params"]


class TestWorkflowSynthesis:
    def test_slides_vs_document_detection(self):
        from fusion_cowork.demand.execute import build_lead_workflow, detect_kind

        assert detect_kind({"title": "做PPT", "description": "", "skills": []}) == "slides"
        assert detect_kind({"title": "写文档", "description": "", "skills": ["docx"]}) == "document"
        wf = build_lead_workflow({"id": 7, "title": "产品介绍", "description": "三个章节", "skills": ["slides"]})
        # compose runs in-workflow (never inside the ingest request — the site
        # POST times out at 10s): demand_compose -> office_slides -> office_artifact
        assert wf["nodes"][0]["name"] == "demand_compose"
        assert wf["nodes"][1]["name"] == "office_slides"
        assert wf["nodes"][2]["name"] == "office_artifact"
        assert wf["edges"] == [
            {"source_id": "compose", "target_id": "gen"},
            {"source_id": "gen", "target_id": "archive"},
            {"source_id": "compose", "target_id": "archive"},
        ]
        assert "产品介绍" in wf["nodes"][0]["config"]["params"]["title"]
        assert "三个章节" in wf["nodes"][0]["config"]["params"]["description"]
        assert "产品介绍" in wf["nodes"][0]["config"]["params"]["fallback_markdown"]
        doc = build_lead_workflow({"id": 8, "title": "周报", "description": "整理", "skills": []})
        assert doc["nodes"][1]["name"] == "office_document"
        assert "周报" in doc["nodes"][0]["config"]["params"]["fallback_markdown"]

    def test_markdown_deterministic(self):
        from fusion_cowork.demand.execute import build_lead_markdown

        lead = {
            "title": "T",
            "description": "D",
            "skills": ["a", "b"],
            "budget_hint": "¥100",
            "matched_capabilities": ["c1"],
        }
        m1 = build_lead_markdown(lead)
        assert m1 == build_lead_markdown(dict(lead))
        assert "- a" in m1 and "Budget: ¥100" in m1 and "c1" in m1
