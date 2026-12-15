# issue #814: real HTTP delivery of the already-built quote.calibration frame
# into supervisor's shared dashboard stream. These tests cover authentication,
# exact envelope preservation, failure visibility and bounded scheduling.

from __future__ import annotations

import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from fusion_cowork.factory.dashboard import (
    build_quote_calibration_frame,
    emit_quote_calibration,
    publish_quote_calibration,
)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": json.loads(body),
            }
        )
        response = b'{"ok":true}' if self.server.accept else b'{"error":"test_rejected"}'
        self.send_response(200 if self.server.accept else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *_args):
        return


@pytest.fixture(autouse=True)
def clear_dashboard_tokens(monkeypatch):
    monkeypatch.delenv("FUSION_SV_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("FUSION_SV_TOKEN", raising=False)


@pytest.fixture
def receiver():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.accept = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _quote() -> dict:
    return {
        "workflow_id": "wf-real-http",
        "complexity": "standard",
        "anchor_price_cny": 12.5,
    }


@pytest.mark.asyncio
async def test_real_http_delivery_preserves_frame_and_authenticates(receiver, monkeypatch):
    server, base = receiver
    monkeypatch.setenv("FUSION_SV_BASE", base)
    monkeypatch.setenv("FUSION_SV_TOKEN", "integration-token")
    frame = build_quote_calibration_frame(_quote())

    delivered = await publish_quote_calibration(frame)

    assert delivered is True
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request["path"] == "/admin/api/dashboard/events"
    assert request["authorization"] == "Bearer integration-token"
    assert request["body"] == frame


@pytest.mark.asyncio
async def test_http_rejection_is_fail_visible_not_raised(receiver, monkeypatch, caplog):
    server, base = receiver
    server.accept = False
    monkeypatch.setenv("FUSION_SV_BASE", base)
    monkeypatch.setenv("FUSION_SV_TOKEN", "integration-token")

    with caplog.at_level(logging.WARNING):
        delivered = await publish_quote_calibration(build_quote_calibration_frame(_quote()))

    assert delivered is False
    assert len(server.requests) == 1
    assert "status=503" in caplog.text
    assert "integration-token" not in caplog.text


@pytest.mark.asyncio
async def test_missing_token_disables_delivery(receiver, monkeypatch):
    server, _base = receiver
    monkeypatch.delenv("FUSION_SV_TOKEN", raising=False)
    assert await publish_quote_calibration(build_quote_calibration_frame(_quote())) is False
    assert server.requests == []


@pytest.mark.asyncio
async def test_emit_schedules_and_drains_real_http_delivery(receiver, monkeypatch):
    server, base = receiver
    monkeypatch.setenv("FUSION_SV_BASE", base)
    monkeypatch.setenv("FUSION_SV_TOKEN", "integration-token")

    frame = emit_quote_calibration(_quote())

    assert frame is not None
    for _ in range(100):
        if server.requests:
            break
        await asyncio.sleep(0.01)
    assert len(server.requests) == 1
    assert server.requests[0]["body"] == frame


@pytest.mark.asyncio
async def test_scoped_token_only_schedules_and_publishes(receiver, monkeypatch):
    server, base = receiver
    monkeypatch.setenv("FUSION_SV_BASE", base)
    monkeypatch.setenv("FUSION_SV_DASHBOARD_TOKEN", "dashboard-only")

    frame = emit_quote_calibration(_quote())

    assert frame is not None
    for _ in range(100):
        if server.requests:
            break
        await asyncio.sleep(0.01)
    assert len(server.requests) == 1
    assert server.requests[0]["authorization"] == "Bearer dashboard-only"


@pytest.mark.asyncio
async def test_scoped_token_takes_precedence_over_global(receiver, monkeypatch):
    server, base = receiver
    monkeypatch.setenv("FUSION_SV_BASE", base)
    monkeypatch.setenv("FUSION_SV_TOKEN", "orchestration-token")
    monkeypatch.setenv("FUSION_SV_DASHBOARD_TOKEN", "dashboard-only")

    assert await publish_quote_calibration(build_quote_calibration_frame(_quote())) is True

    assert server.requests[0]["authorization"] == "Bearer dashboard-only"
