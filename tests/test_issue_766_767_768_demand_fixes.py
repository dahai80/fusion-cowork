# issues #766/#767/#768: demand funnel hardening batch.
# - #767: POST /api/demand/leads/{id}/relaunch — a failed pipeline run left the
#   approved lead stuck with no retry path. Relaunch reuses the bound run's
#   workflow_def, starts a fresh run, rebinds run_id. Only approved/running
#   leads with a terminal-failed bound run qualify.
# - #768: ~/.fusion-cowork/demand.env durable credential env (GLM / studio /
#   GitHub keys) — the IMAP env file whitelist ignored these keys; loader uses
#   setdefault so the process env keeps priority.
# (#766 match_score 0-1 normalization is pinned by the updated
# tests/test_issue_705_llm_classify.py assertions.)

from __future__ import annotations

import asyncio

import pytest

STATIC_KEY = "fc-web-test-766"


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine import PermissionManager, WorkflowEngine
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)
    monkeypatch.setenv("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "0")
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


_FAILED_RECORD = {
    "run_id": "run_old",
    "status": "failed",
    "workflow_name": "demand-pipeline",
    "source": "demand",
    "labels": {"k": "v"},
    "memory": False,
    "workflow_def": {"name": "demand-pipeline", "nodes": [], "edges": []},
}


class TestRelaunch:
    def test_relaunch_failed_run_rebinds(self, api, monkeypatch):
        from fusion_cowork.server import web_api

        tc, db_path, monkeypatch = api
        started_with = {}

        def _fake_start(self, workflow_def, **kwargs):
            started_with["workflow_def"] = workflow_def
            started_with.update(kwargs)
            return {"run_id": "run_new766", "status": "running"}

        monkeypatch.setattr(web_api.RunRegistry, "get", lambda self, rid: dict(_FAILED_RECORD, run_id=rid))
        monkeypatch.setattr(web_api.RunRegistry, "start", _fake_start)
        lead_id = _insert_lead(
            db_path,
            {
                "message_id": "direct-r",
                "source": "direct",
                "external_id": "r-1",
                "title": "t",
                "description": "d",
                "status": "approved",
            },
        )
        _update_run(db_path, lead_id, "run_old")
        resp = tc.post(f"/api/demand/leads/{lead_id}/relaunch", headers=_auth())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["run_id"] == "run_new766"
        assert body["previous_run_id"] == "run_old"
        assert body["lead"]["run_id"] == "run_new766"
        assert started_with["workflow_def"]["name"] == "demand-pipeline"
        assert started_with["source"] == "demand"

    def test_relaunch_non_approved_409(self, api, monkeypatch):
        tc, db_path, monkeypatch = api
        lead_id = _insert_lead(
            db_path,
            {
                "message_id": "direct-n",
                "source": "direct",
                "external_id": "n-1",
                "title": "t",
                "description": "d",
                "status": "matched",
            },
        )
        resp = tc.post(f"/api/demand/leads/{lead_id}/relaunch", headers=_auth())
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "invalid_status"

    def test_relaunch_no_run_bound_409(self, api, monkeypatch):
        tc, db_path, monkeypatch = api
        lead_id = _insert_lead(
            db_path,
            {
                "message_id": "direct-u",
                "source": "direct",
                "external_id": "u-1",
                "title": "t",
                "description": "d",
                "status": "approved",
            },
        )
        resp = tc.post(f"/api/demand/leads/{lead_id}/relaunch", headers=_auth())
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "no_run_bound"

    def test_relaunch_run_missing_404(self, api, monkeypatch):
        tc, db_path, monkeypatch = api
        lead_id = _insert_lead(
            db_path,
            {
                "message_id": "direct-m",
                "source": "direct",
                "external_id": "m-1",
                "title": "t",
                "description": "d",
                "status": "approved",
            },
        )
        _update_run(db_path, lead_id, "run_ghost")
        resp = tc.post(f"/api/demand/leads/{lead_id}/relaunch", headers=_auth())
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "run_not_found"

    def test_relaunch_run_not_failed_409(self, api, monkeypatch):
        from fusion_cowork.server import web_api

        tc, db_path, monkeypatch = api
        monkeypatch.setattr(
            web_api.RunRegistry, "get", lambda self, rid: dict(_FAILED_RECORD, run_id=rid, status="success")
        )
        lead_id = _insert_lead(
            db_path,
            {
                "message_id": "direct-s",
                "source": "direct",
                "external_id": "s-1",
                "title": "t",
                "description": "d",
                "status": "approved",
            },
        )
        _update_run(db_path, lead_id, "run_ok")
        resp = tc.post(f"/api/demand/leads/{lead_id}/relaunch", headers=_auth())
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "run_not_failed"

    def test_relaunch_unknown_lead_404(self, api, monkeypatch):
        tc, _, _ = api
        resp = tc.post("/api/demand/leads/999/relaunch", headers=_auth())
        assert resp.status_code == 404


def _update_run(db_path, lead_id, run_id):
    from fusion_cowork.demand.store import LeadStore

    async def _run():
        store = LeadStore(db_path)
        await store.connect()
        try:
            await store.update_lead(lead_id, {"run_id": run_id})
        finally:
            await store.close()

    asyncio.run(_run())


class TestCredentialEnv:
    def test_load_parses_whitelisted_keys_only(self, tmp_path, monkeypatch):
        from fusion_cowork.demand.settings import credential_env_path, load_credential_env

        env_file = tmp_path / "demand.env"
        env_file.write_text(
            "# comment\n"
            "FUSION_GLM_API_KEY=glm-k\n"
            "FUSION_AGENT_STUDIO_API_KEY=studio-k\n"
            "GITHUB_TOKEN=gh-k\n"
            "NOT_WHITELISTED=x\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("FUSION_COWORK_DEMAND_ENV", str(env_file))
        for k in ("FUSION_GLM_API_KEY", "FUSION_AGENT_STUDIO_API_KEY", "GITHUB_TOKEN"):
            monkeypatch.delenv(k, raising=False)
        assert credential_env_path() == env_file
        parsed = load_credential_env()
        assert parsed["FUSION_GLM_API_KEY"] == "glm-k"
        assert "NOT_WHITELISTED" not in parsed
        import os

        assert os.environ["GITHUB_TOKEN"] == "gh-k"
        # loader writes os.environ directly (setdefault) — pop so the leak
        # does not cross into other tests (monkeypatch cannot undo it)
        for k in ("FUSION_GLM_API_KEY", "FUSION_AGENT_STUDIO_API_KEY", "GITHUB_TOKEN"):
            os.environ.pop(k, None)

    def test_process_env_wins_over_file(self, tmp_path, monkeypatch):
        from fusion_cowork.demand.settings import load_credential_env

        env_file = tmp_path / "demand.env"
        env_file.write_text("FUSION_GLM_API_KEY=from-file\n", encoding="utf-8")
        monkeypatch.setenv("FUSION_COWORK_DEMAND_ENV", str(env_file))
        monkeypatch.setenv("FUSION_GLM_API_KEY", "from-process")
        load_credential_env()
        import os

        assert os.environ["FUSION_GLM_API_KEY"] == "from-process"

    def test_missing_file_is_noop(self, tmp_path, monkeypatch):
        from fusion_cowork.demand.settings import load_credential_env

        monkeypatch.setenv("FUSION_COWORK_DEMAND_ENV", str(tmp_path / "absent.env"))
        assert load_credential_env() == {}

    def test_cloud_client_picks_key_from_file(self, tmp_path, monkeypatch):
        from fusion_cowork.demand.draft import CloudGLMClient

        env_file = tmp_path / "demand.env"
        env_file.write_text("FUSION_GLM_API_KEY=glm-file-k\n", encoding="utf-8")
        monkeypatch.setenv("FUSION_COWORK_DEMAND_ENV", str(env_file))
        monkeypatch.delenv("FUSION_GLM_API_KEY", raising=False)
        monkeypatch.delenv("FUSION_CLIENT_KEY", raising=False)
        client = CloudGLMClient()
        assert client.enabled is True
        assert client.api_key == "glm-file-k"
        import os

        os.environ.pop("FUSION_GLM_API_KEY", None)  # loader wrote it directly
