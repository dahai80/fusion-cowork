# issue #819: the quote engine must be reachable through the authenticated
# production web API, with its calibration publication scheduled by the request.

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fusion_cowork.factory.dashboard import latest_quote_calibration_frame, reset_quote_calibration_cache
from fusion_cowork.server import web_api

_STATIC_KEY = "test-key-819"


class _FakeEngine:
    def list_executions(self, limit=100):
        tokens = {"total_tokens": 1_000_000, "prompt_tokens": 1_000_000, "cached_tokens": 200_000}
        return [SimpleNamespace(workflow_id="wf-819", steps=[SimpleNamespace(tokens=tokens)])]


@pytest.fixture
def client(monkeypatch, tmp_path):
    reset_quote_calibration_cache()
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", _STATIC_KEY)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    app = web_api.create_web_app(
        engine=_FakeEngine(),
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    with TestClient(app) as test_client:
        yield test_client
    reset_quote_calibration_cache()


def _auth():
    return {"Authorization": f"Bearer {_STATIC_KEY}"}


def test_quote_request_computes_quote_and_schedules_publication(client, monkeypatch):
    scheduled = []
    monkeypatch.setattr("fusion_cowork.factory.dashboard.schedule_quote_calibration_publish", scheduled.append)
    response = client.post(
        "/api/factory/quote",
        headers=_auth(),
        json={
            "workflow_id": "wf-819",
            "complexity": "standard",
            "est_price_cny": 50,
            "token_cost_cny_per_mtok": 10,
        },
    )
    assert response.status_code == 200, response.text
    quote = response.json()
    assert quote["workflow_id"] == "wf-819"
    assert quote["p80_tokens"] == 1_000_000
    assert quote["cache_hit_ratio"] == 0.2
    assert quote["anchor_price_cny"] == 15.52
    assert quote["price_cny"] == 16
    assert len(scheduled) == 1
    assert scheduled[0]["event_type"] == "quote.calibration"
    assert latest_quote_calibration_frame() == scheduled[0]


def test_quote_request_requires_authentication(client):
    response = client.post("/api/factory/quote", json={"workflow_id": "wf-819"})
    assert response.status_code == 401


def test_quote_request_rejects_missing_workflow_id(client):
    response = client.post("/api/factory/quote", headers=_auth(), json={})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_quote"
    assert "workflow_id" in response.json()["detail"]["message"]


def test_quote_request_rejects_negative_cost(client):
    response = client.post(
        "/api/factory/quote",
        headers=_auth(),
        json={"workflow_id": "wf-819", "token_cost_cny_per_mtok": -1},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_quote"


@pytest.mark.parametrize("raw_cost", ["1e309", "NaN"])
def test_quote_request_rejects_non_finite_cost(client, raw_cost):
    response = client.post(
        "/api/factory/quote",
        headers={**_auth(), "Content-Type": "application/json"},
        content=f'{{"workflow_id":"wf-819","token_cost_cny_per_mtok":{raw_cost}}}',
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_quote"
    assert latest_quote_calibration_frame() is None


def test_quote_request_rejects_unknown_complexity(client):
    response = client.post(
        "/api/factory/quote",
        headers=_auth(),
        json={"workflow_id": "wf-819", "complexity": "unknown"},
    )
    assert response.status_code == 400
