# issue #797: quote.calibration DashboardEventV1 frames from the quoting
# engine — build/validate against the fusion-core contract, emission via the
# lifecycle bus, quoting-engine wiring, and the web poll fallback endpoint.

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fusion_cowork.factory.dashboard import (
    SCHEMA_VERSION,
    build_quote_calibration_frame,
    emit_quote_calibration,
    latest_quote_calibration_frame,
    reset_quote_calibration_cache,
    validate_dashboard_frame,
)
from fusion_cowork.factory.quoting import quote_order

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_quote_calibration_cache()
    yield
    reset_quote_calibration_cache()


def _quote(anchor: float = 12.5) -> dict:
    return {
        "workflow_id": "wf-1",
        "complexity": "standard",
        "complexity_coefficient": 1.6,
        "p80_tokens": 5000,
        "samples": 3,
        "cache_hit_ratio": 0.2,
        "kv_cache_discount": 0.88,
        "anchor_price_cny": anchor,
        "est_price_cny": 20,
        "bounded": True,
        "price_cny": 12,
    }


class TestFrameBuild:
    def test_frame_matches_contract(self):
        frame = build_quote_calibration_frame(_quote())
        assert set(frame) == {"schema_version", "event_type", "ts", "source", "payload"}
        assert frame["schema_version"] == SCHEMA_VERSION
        assert frame["event_type"] == "quote.calibration"
        assert frame["source"] == "cowork"
        assert TS_RE.match(frame["ts"])
        payload = frame["payload"]
        assert payload["p80_anchor"] == 12.5
        assert payload["complexity"] == {"low": 1.0, "mid": 1.6, "high": 2.8}
        assert 0 < payload["kv_discount"] < 1

    def test_kv_discount_env_override(self, monkeypatch):
        monkeypatch.setenv("FUSION_FACTORY_KV_DISCOUNT", "0.3")
        frame = build_quote_calibration_frame(_quote())
        assert frame["payload"]["kv_discount"] == 0.3

    def test_anchor_defaults_to_zero_when_missing(self):
        frame = build_quote_calibration_frame({"complexity": "simple"})
        assert frame["payload"]["p80_anchor"] == 0.0


class TestFrameValidate:
    def test_rejects_missing_key(self):
        frame = build_quote_calibration_frame(_quote())
        del frame["source"]
        with pytest.raises(ValueError, match="missing required keys"):
            validate_dashboard_frame(frame)

    def test_rejects_unknown_key(self):
        frame = build_quote_calibration_frame(_quote())
        frame["extra"] = 1
        with pytest.raises(ValueError, match="additionalProperties=false"):
            validate_dashboard_frame(frame)

    def test_rejects_bad_event_type(self):
        frame = build_quote_calibration_frame(_quote())
        frame["event_type"] = "quote.nope"
        with pytest.raises(ValueError, match="event_type"):
            validate_dashboard_frame(frame)

    def test_rejects_bad_ts(self):
        frame = build_quote_calibration_frame(_quote())
        frame["ts"] = "not-a-time"
        with pytest.raises(ValueError, match="date-time"):
            validate_dashboard_frame(frame)


class TestEmission:
    def test_emit_updates_latest_cache(self):
        frame = emit_quote_calibration(_quote(7.25))
        assert frame is not None
        assert latest_quote_calibration_frame() == frame

    def test_emit_sends_to_lifecycle_bus(self):
        from fusion_cowork.engine.lifecycle import get_lifecycle_bus, reset_lifecycle_bus

        reset_lifecycle_bus()
        try:
            seen = []
            get_lifecycle_bus().subscribe(lambda ev: seen.append(ev))
            emit_quote_calibration(_quote())
            assert len(seen) == 1
            assert seen[0].event == "quote.calibration"
            assert seen[0].payload["event_type"] == "quote.calibration"
        finally:
            reset_lifecycle_bus()

    def test_emit_never_raises_on_bad_quote(self):
        assert emit_quote_calibration({"complexity": "ok"}) is not None
        assert emit_quote_calibration(None) is None
        assert latest_quote_calibration_frame() is not None


class TestQuotingWiring:
    def test_quote_order_emits_frame(self, monkeypatch):
        monkeypatch.delenv("FUSION_FACTORY_KV_DISCOUNT", raising=False)
        quote = quote_order(None, "wf-q", complexity="standard", est_price_cny=50, token_cost_cny_per_mtok=2.0)
        frame = latest_quote_calibration_frame()
        assert frame is not None
        assert frame["payload"]["p80_anchor"] == float(quote["anchor_price_cny"])
        assert frame["payload"]["complexity"]["mid"] == 1.6


class TestWebEndpoint:
    def _client(self) -> TestClient:
        from fusion_cowork.server.web_api import _add_quote_calibration_route

        app = FastAPI()
        _add_quote_calibration_route(app)
        return TestClient(app)

    def test_pending_when_no_frame(self):
        resp = self._client().get("/api/factory/quote-calibration")
        assert resp.status_code == 200
        assert resp.json() == {"frame": None, "status": "pending"}

    def test_returns_latest_frame(self):
        emit_quote_calibration(_quote(3.5))
        resp = self._client().get("/api/factory/quote-calibration")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["frame"]["payload"]["p80_anchor"] == 3.5
