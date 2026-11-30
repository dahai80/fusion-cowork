"""issue #684: per-run budget read surface — GET /api/runs/{run_id}/budget exposes the
run's token rollup + engine budget-funnel state (limits/hard-stop) for the flow page
quota badge (plan D2). Read-only, no new accounting; no funnel wired = limits null."""

from __future__ import annotations

STATIC_KEY = "test-key-684"

WF_DEF = {
    "name": "wf-684",
    "nodes": [
        {"id": "n1", "name": "merge", "config": {}},
        {"id": "n2", "name": "merge", "config": {}},
    ],
    "edges": [{"source_id": "n1", "target_id": "n2"}],
}


def _make_client(monkeypatch, tmp_path, budget_env=None):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)
    if budget_env is None:
        monkeypatch.delenv("FUSION_COWORK_RUN_MAX_BUDGET_USD", raising=False)
    else:
        monkeypatch.setenv("FUSION_COWORK_RUN_MAX_BUDGET_USD", budget_env)
    web_api._WEB_DIR = tmp_path / "web"
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app)


def _headers():
    return {"Authorization": f"Bearer {STATIC_KEY}"}


def _wait_terminal(tc, run_id, timeout=8.0):
    import time

    for _ in range(int(timeout * 20)):
        r = tc.get(f"/api/runs/{run_id}", headers=_headers())
        if r.status_code == 200 and r.json()["status"] not in ("running", "pending"):
            return r.json()
        time.sleep(0.05)
    raise AssertionError("run not terminal within timeout")


def _start_run(tc):
    r = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers())
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    _wait_terminal(tc, run_id)
    return run_id


class TestRunBudget:
    def test_budget_shape_no_funnel(self, monkeypatch, tmp_path):
        tc = _make_client(monkeypatch, tmp_path)
        run_id = _start_run(tc)
        r = tc.get(f"/api/runs/{run_id}/budget", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["run_id"] == run_id
        assert body["status"] == "success"
        assert set(body["tokens_used"].keys()) == {"prompt_tokens", "completion_tokens", "total_tokens"}
        assert isinstance(body["spend_usd"], (int, float))
        assert body["hard_stop_triggered"] is False
        assert body["funnel"] is None
        # no funnel wired = limits null (badge stays unrendered, never faked)
        assert body["limits"] is None

    def test_budget_404_unknown_run(self, monkeypatch, tmp_path):
        tc = _make_client(monkeypatch, tmp_path)
        r = tc.get("/api/runs/run_684_ghost/budget", headers=_headers())
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "not_found"

    def test_budget_funnel_wired_from_env(self, monkeypatch, tmp_path):
        tc = _make_client(monkeypatch, tmp_path, budget_env="5.0")
        run_id = _start_run(tc)
        r = tc.get(f"/api/runs/{run_id}/budget", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["limits"] is not None
        assert body["limits"]["enforce"] is True
        assert body["limits"]["max_budget_usd"] == 5.0
        assert body["limits"]["exceeded"] is False
        assert body["limits"]["scope"] == "engine"
        assert body["hard_stop_triggered"] is False

    def test_budget_funnel_invalid_env_ignored(self, monkeypatch, tmp_path):
        tc = _make_client(monkeypatch, tmp_path, budget_env="not-a-number")
        r = tc.get("/api/runs/run_684_x/budget", headers=_headers())
        assert r.status_code == 404  # endpoint reachable; env value must not crash wiring

    def test_hard_stop_detected_from_record(self, monkeypatch, tmp_path):
        tc = _make_client(monkeypatch, tmp_path, budget_env="5.0")
        registry = getattr(tc.app.state, "run_registry", None)
        assert registry is not None
        registry._runs["run_684_hs"] = {
            "run_id": "run_684_hs",
            "status": "failed",
            "steps": [],
            "error": "预算耗尽: 执行被中止",
            "tokens": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "spend_usd": 0.0,
        }
        r = tc.get("/api/runs/run_684_hs/budget", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["hard_stop_triggered"] is True
        assert body["funnel"] == "budget"
        assert body["tokens_used"]["total_tokens"] == 15

    def test_service_key_read_in_scope(self, monkeypatch, tmp_path):
        tc = _make_client(monkeypatch, tmp_path)
        monkeypatch.setenv("FUSION_COWORK_SERVICE_KEY", "svc-684")
        run_id = _start_run(tc)
        r = tc.get(f"/api/runs/{run_id}/budget", headers={"Authorization": "Bearer svc-684"})
        assert r.status_code == 200, r.text
