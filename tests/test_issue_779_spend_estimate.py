"""issue #779: pre-run spend estimate — honest estimator over the engine's
execution history. Covers: missing workflow_id / engine / history degrade
with reasons, mean/range tokens from mixed samples, price-env USD estimate,
and the POST /api/ai/estimate-spend route."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fusion_cowork.engine.spend_estimate import estimate_workflow_spend

_STATIC_KEY = "test-key-779"


def _exec(workflow_id, token_totals):
    steps = [
        SimpleNamespace(tokens={"total_tokens": t, "prompt_tokens": t, "completion_tokens": 0}) for t in token_totals
    ]
    return SimpleNamespace(workflow_id=workflow_id, steps=steps)


class _FakeEngine:
    def __init__(self, executions):
        self._executions = executions

    def list_executions(self, limit=20):
        return self._executions[:limit]


def test_no_workflow_id_not_estimable():
    est = estimate_workflow_spend(_FakeEngine([]), "")
    assert est == {"estimable": False, "reason": "no_workflow_id", "samples": 0}


def test_engine_unavailable_not_estimable():
    est = estimate_workflow_spend(None, "wf-1")
    assert est["estimable"] is False and est["reason"] == "engine_unavailable"


def test_no_token_history_not_estimable():
    engine = _FakeEngine([_exec("other-wf", [100]), _exec("wf-1", [0])])
    est = estimate_workflow_spend(engine, "wf-1")
    assert est["estimable"] is False
    assert est["reason"] == "no_token_history"
    assert est["samples"] == 0


def test_estimate_from_history(monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_SPEND_USD_PER_MTOK", "2.0")
    engine = _FakeEngine(
        [
            _exec("wf-1", [1000, 3000]),  # 4000 total
            _exec("wf-1", [6000]),  # 6000 total
            _exec("other-wf", [999999]),  # filtered out by workflow_id
        ]
    )
    est = estimate_workflow_spend(engine, "wf-1")
    assert est["estimable"] is True
    assert est["samples"] == 2
    assert est["tokens"] == {"mean": 5000, "min": 4000, "max": 6000}
    assert est["spend_usd"] == 0.01  # 5000 / 1e6 * 2.0
    assert est["spend_estimable"] is True


def test_price_not_configured_reason(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_SPEND_USD_PER_MTOK", raising=False)
    engine = _FakeEngine([_exec("wf-1", [1000])])
    est = estimate_workflow_spend(engine, "wf-1")
    assert est["estimable"] is True
    assert est["spend_estimable"] is False
    assert est["reason"] == "price_not_configured"
    assert est["spend_usd"] == 0.0


def test_history_failure_degrades():
    class _BrokenEngine:
        def list_executions(self, limit=20):
            raise RuntimeError("boom")

    est = estimate_workflow_spend(_BrokenEngine(), "wf-1")
    assert est["estimable"] is False
    assert est["reason"] == "no_token_history"


class TestEstimateRoute:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from fusion_cowork.server import web_api

        monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", _STATIC_KEY)
        monkeypatch.setattr(web_api, "_module_key", lambda: "")
        monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
        app = web_api.create_web_app(
            dist_dir=tmp_path / "no-dist",
            store_root=tmp_path / "workflows",
            space_data_dir=tmp_path / "spaces",
        )
        return TestClient(app)

    def _auth(self):
        return {"Authorization": f"Bearer {_STATIC_KEY}"}

    def test_estimate_route_no_history(self, client):
        resp = client.post("/api/ai/estimate-spend", json={"workflow_id": "wf-unknown-779"}, headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["estimable"] is False
        assert body["reason"] == "no_token_history"

    def test_estimate_route_missing_id(self, client):
        resp = client.post("/api/ai/estimate-spend", json={}, headers=self._auth())
        assert resp.status_code == 200
        assert resp.json()["reason"] == "no_workflow_id"
