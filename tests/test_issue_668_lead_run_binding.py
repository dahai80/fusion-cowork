# issue #668: lead ↔ run binding — POST /api/runs accepts lead_id (validated before
# start, persisted after), POST /api/demand/leads/{id}/bind_run for already-spawned
# runs, GET /api/demand/leads/{id}/run resolves lead → run in one hop. Pre-execution
# leads expose run_id as absent (not empty string).

import sqlite3

import pytest


def _workflow_def():
    return {
        "name": "wf668",
        "nodes": [{"id": "n1", "name": "shell_echo", "config": {"params": {"command": "echo hi"}}}],
        "edges": [],
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "k668")
    monkeypatch.setenv("FUSION_COWORK_HITL_PAUSE", "0")
    # issue #763: pin the pre-auto-execute contract; the auto-execute leg is
    # covered by tests/test_issue_763_direct_execute.py
    monkeypatch.setenv("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "0")
    # Hermetic tests: an ambient FUSION_CLIENT_KEY from a dev shell would make
    # CloudGLMClient enabled and call the real gateway.
    for _name in ("FUSION_CLIENT_KEY", "FUSION_GLM_API_KEY", "FUSION_GLM_BASE_URL", "FUSION_GLM_MODEL"):
        monkeypatch.delenv(_name, raising=False)
    from fusion_cowork.engine import PermissionLevel, PermissionManager, WorkflowEngine

    pm = PermissionManager(level=PermissionLevel.BYPASS)
    eng = WorkflowEngine(permission_manager=pm, hitl_pause=False)
    from fusion_cowork.server import web_api

    db_path = str(tmp_path / "demand.db")
    app = web_api.create_web_app(
        engine=eng,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
        demand_db_path=db_path,
    )
    auth = {"Authorization": "Bearer k668"}
    with TestClient(app) as client:
        yield client, auth, db_path


def _ingest(client, auth, external_id="668-1"):
    r = client.post(
        "/api/demand/leads",
        json={
            "source": "direct",
            "external_id": external_id,
            "title": "Build a widget",
            "description": "need a widget",
        },
        headers=auth,
    )
    assert r.status_code == 201, r.text
    return r.json()["lead_id"]


class TestLeadRunBinding:
    def test_spawn_with_lead_id_binds_and_exposes(self, api):
        client, auth, _ = api
        lead_id = _ingest(client, auth)
        r = client.post(
            "/api/runs",
            json={"workflow": _workflow_def(), "lead_id": lead_id},
            headers=auth,
        )
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]
        detail = client.get(f"/api/demand/leads/{lead_id}", headers=auth).json()
        assert detail["run_id"] == run_id
        run_res = client.get(f"/api/demand/leads/{lead_id}/run", headers=auth)
        assert run_res.status_code == 200, run_res.text
        data = run_res.json()
        assert data["run_id"] == run_id
        assert data["run"]["run_id"] == run_id

    def test_spawn_unknown_lead_404_no_orphan(self, api):
        client, auth, _ = api
        r = client.post("/api/runs", json={"workflow": _workflow_def(), "lead_id": 9999}, headers=auth)
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "not_found"

    def test_spawn_bad_lead_id_type_400(self, api):
        client, auth, _ = api
        r = client.post("/api/runs", json={"workflow": _workflow_def(), "lead_id": "one"}, headers=auth)
        assert r.status_code == 400

    def test_unbound_lead_run_id_absent(self, api):
        client, auth, _ = api
        lead_id = _ingest(client, auth, external_id="668-unbound")
        detail = client.get(f"/api/demand/leads/{lead_id}", headers=auth).json()
        assert "run_id" not in detail
        r = client.get(f"/api/demand/leads/{lead_id}/run", headers=auth)
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "run_not_bound"

    def test_bind_run_route(self, api):
        client, auth, _ = api
        lead_id = _ingest(client, auth, external_id="668-bind")
        spawned = client.post("/api/runs", json={"workflow": _workflow_def()}, headers=auth).json()["run_id"]
        r = client.post(f"/api/demand/leads/{lead_id}/bind_run", json={"run_id": spawned}, headers=auth)
        assert r.status_code == 200, r.text
        assert r.json()["run_id"] == spawned
        # unknown run 404, unknown lead 404
        r2 = client.post(f"/api/demand/leads/{lead_id}/bind_run", json={"run_id": "run_missing"}, headers=auth)
        assert r2.status_code == 404
        assert r2.json()["detail"]["code"] == "run_not_found"
        r3 = client.post("/api/demand/leads/9999/bind_run", json={"run_id": spawned}, headers=auth)
        assert r3.status_code == 404
        # empty run_id 400
        r4 = client.post(f"/api/demand/leads/{lead_id}/bind_run", json={"run_id": ""}, headers=auth)
        assert r4.status_code == 400

    def test_lead_run_404_unknown_lead(self, api):
        client, auth, _ = api
        assert client.get("/api/demand/leads/9999/run", headers=auth).status_code == 404

    def test_list_route_exposes_bound_run_id(self, api):
        client, auth, _ = api
        lead_id = _ingest(client, auth, external_id="668-list")
        _ingest(client, auth, external_id="668-list-unbound")
        client.post("/api/runs", json={"workflow": _workflow_def(), "lead_id": lead_id}, headers=auth)
        items = client.get("/api/demand/leads", headers=auth).json()["leads"]
        row = next(x for x in items if x["id"] == lead_id)
        assert row.get("run_id")
        # unbound leads in the same list carry no run_id key
        unbound = next(x for x in items if "run_id" not in x)
        assert unbound is not None

    def test_migration_adds_run_id_column(self, tmp_path):
        # pre-0.5.153 DB (no run_id column) upgrades on connect
        db = tmp_path / "old.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL DEFAULT 'unknown', "
            "external_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'normalized')"
        )
        conn.execute("INSERT INTO leads (status) VALUES ('approved')")
        conn.commit()
        conn.close()
        import asyncio

        from fusion_cowork.demand.store import LeadStore

        async def run():
            store = LeadStore(str(db))
            await store.connect()
            try:
                lead = await store.get_lead(1)
                assert "run_id" not in lead
                await store.update_lead(1, {"run_id": "run_abc"})
                lead2 = await store.get_lead(1)
                assert lead2["run_id"] == "run_abc"
            finally:
                await store.close()

        asyncio.run(run())
