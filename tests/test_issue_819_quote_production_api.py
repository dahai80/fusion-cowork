from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fusion_cowork.engine.workflow import WorkflowEngine
from fusion_cowork.factory.dashboard import reset_quote_calibration_cache
from fusion_cowork.server import web_api

_STATIC_KEY = "test-key-819"


def _execution(workflow_id: str, total: int, cached: int):
    step = SimpleNamespace(
        tokens={
            "total_tokens": total,
            "prompt_tokens": total,
            "completion_tokens": 0,
            "cached_tokens": cached,
        }
    )
    return SimpleNamespace(workflow_id=workflow_id, steps=[step])


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_quote_calibration_cache()
    yield
    reset_quote_calibration_cache()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", _STATIC_KEY)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    engine = WorkflowEngine()
    executions = [_execution("wf-quote-819", 1_000_000, 500_000), _execution("wf-quote-819", 2_000_000, 0)]
    monkeypatch.setattr(engine, "list_executions", lambda limit=20: executions[:limit])
    app = web_api.create_web_app(
        engine=engine,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app)


def _auth():
    return {"Authorization": f"Bearer {_STATIC_KEY}"}


def test_quote_requires_authentication(client):
    resp = client.post("/api/factory/quote", json={"workflow_id": "wf-quote-819"})
    assert resp.status_code == 401


def test_quote_computes_frame_and_schedules_supervisor_publication(client, monkeypatch):
    published = []
    monkeypatch.setattr("fusion_cowork.factory.dashboard.schedule_quote_calibration_publish", published.append)
    resp = client.post(
        "/api/factory/quote",
        headers=_auth(),
        json={
            "workflow_id": "wf-quote-819",
            "complexity": "standard",
            "est_price_cny": 50,
            "token_cost_cny_per_mtok": 10,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["quote"]["p80_tokens"] == 2_000_000
    assert body["quote"]["samples"] == 2
    assert body["quote"]["cache_hit_ratio"] == 0.1667
    assert body["quote"]["anchor_price_cny"] == 31.2
    assert body["quote"]["price_cny"] == 31
    assert body["frame"]["event_type"] == "quote.calibration"
    assert body["frame"]["payload"]["p80_anchor"] == 31.2
    assert published == [body["frame"]]


def test_quote_rejects_missing_workflow_id(client):
    resp = client.post("/api/factory/quote", headers=_auth(), json={})
    assert resp.status_code == 400
    assert "workflow_id" in resp.json()["detail"]["message"]


def test_quote_rejects_unknown_complexity(client):
    resp = client.post(
        "/api/factory/quote",
        headers=_auth(),
        json={"workflow_id": "wf-quote-819", "complexity": "unknown"},
    )
    assert resp.status_code == 400
    assert "unknown complexity" in resp.json()["detail"]["message"]


def test_quote_without_history_reports_reason(client):
    resp = client.post(
        "/api/factory/quote",
        headers=_auth(),
        json={"workflow_id": "wf-no-history", "est_price_cny": 20},
    )
    assert resp.status_code == 200
    assert resp.json()["quote"]["reason"] == "no_token_history"
    assert resp.json()["quote"]["price_cny"] == 20
