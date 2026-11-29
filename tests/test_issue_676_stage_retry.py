"""issue #676: per-stage retry — POST /api/runs/{run_id}/stages/{stage_id}/retry relaunches the
SAME run in place: the failed stage + its downstream re-execute, unchanged prior outputs
(upstream successes and independent branches) replay from the resume snapshot; the retried
stage's step log carries a cross-execution attempt index (#182-consistent)."""

from __future__ import annotations

import logging

import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.nodes import import_all_nodes

import_all_nodes()

logger = logging.getLogger(__name__)

STATIC_KEY = "test-key-676"
SVC_KEY = "svc-key-676"


@register_node
class Flaky676Node(BaseNode):
    name = "flaky_676"
    display_name = "Flaky676"
    category = NodeCategory.LOGIC
    description = "test-only: fails the first call per node_id, succeeds after"
    _calls: dict = {}

    async def execute(self, inputs: dict) -> NodeResult:
        nid = self.id
        n = Flaky676Node._calls.get(nid, 0) + 1
        Flaky676Node._calls[nid] = n
        logger.info(f"flaky_676 node={nid} call={n}")
        if n == 1:
            return NodeResult(status=NodeStatus.FAILED, error="flaky first call", summary="flaky first call")
        return NodeResult(status=NodeStatus.SUCCESS, data={"calls": n}, summary="flaky ok")


@register_node
class Count676Node(BaseNode):
    name = "count_676"
    display_name = "Count676"
    category = NodeCategory.LOGIC
    description = "test-only: always succeeds, counts calls per node_id"
    _calls: dict = {}

    async def execute(self, inputs: dict) -> NodeResult:
        nid = self.id
        n = Count676Node._calls.get(nid, 0) + 1
        Count676Node._calls[nid] = n
        logger.info(f"count_676 node={nid} call={n}")
        return NodeResult(status=NodeStatus.SUCCESS, data={"calls": n}, summary="count ok")


@pytest.fixture(autouse=True)
def _reset_counters():
    # shard/full-suite runs: an earlier test may have wiped the class-level registry —
    # re-register our inline nodes (idempotent: same class object passes the anti-hijack check)
    NodeRegistry.register(Flaky676Node, force=True)
    NodeRegistry.register(Count676Node, force=True)
    Flaky676Node._calls = {}
    Count676Node._calls = {}
    yield
    Flaky676Node._calls = {}
    Count676Node._calls = {}


WF_DEF = {
    "name": "wf-676",
    "nodes": [
        {"id": "up", "name": "count_676", "config": {}},
        {"id": "boom", "name": "flaky_676", "config": {}},
        {"id": "down", "name": "count_676", "config": {}},
    ],
    "edges": [
        {"source_id": "up", "target_id": "boom"},
        {"source_id": "boom", "target_id": "down"},
    ],
}

BRANCH_WF = {
    "name": "wf-676-branch",
    "nodes": [
        {"id": "up", "name": "count_676", "config": {}},
        {"id": "side", "name": "count_676", "config": {}},
        {"id": "boom", "name": "flaky_676", "config": {}},
    ],
    "edges": [
        {"source_id": "up", "target_id": "side"},
        {"source_id": "up", "target_id": "boom"},
    ],
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)
    web_api._WEB_DIR = tmp_path / "web"
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app), app


def _headers(key=STATIC_KEY):
    return {"Authorization": f"Bearer {key}"}


def _wait_terminal(tc, run_id, timeout=8.0):
    import time

    for _ in range(int(timeout * 20)):
        r = tc.get(f"/api/runs/{run_id}", headers=_headers())
        if r.status_code == 200 and r.json()["status"] not in ("running", "pending"):
            return r.json()
        time.sleep(0.05)
    raise AssertionError("run not terminal within timeout")


def _start_failed_run(tc, wf=WF_DEF):
    r = tc.post("/api/runs", json={"workflow": wf, "name": wf["name"]}, headers=_headers())
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    rec = _wait_terminal(tc, run_id)
    assert rec["status"] == "failed", rec
    return run_id, rec


class TestStageRetry:
    def test_retry_reexecutes_failed_stage_and_downstream_reuses_upstream(self, client):
        tc, app = client
        run_id, rec = _start_failed_run(tc)
        # first pass: up ran once, boom failed, down never ran
        assert Count676Node._calls.get("up") == 1
        assert Flaky676Node._calls.get("boom") == 1
        assert "down" not in Count676Node._calls

        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["run_id"] == run_id  # same run, in place — not a new run
        assert body["retried_stage"] == "boom"
        assert body["attempt"] == 2
        assert body["downstream_reexecuted"] == ["down"]
        assert body["snapshot_steps"] == 1  # only "up" reused

        rec2 = _wait_terminal(tc, run_id)
        assert rec2["status"] == "success"
        # upstream NOT re-executed, failed stage + downstream re-executed
        assert Count676Node._calls.get("up") == 1
        assert Flaky676Node._calls.get("boom") == 2
        assert Count676Node._calls.get("down") == 1
        # timeline: snapshot skip + fresh attempts
        steps = {s["node_id"]: s for s in rec2["steps"]}
        assert steps["up"]["status"] == "skipped"
        assert steps["boom"]["status"] == "success"
        # issue #182-consistent cross-execution attempt index + previous error continuity
        assert steps["boom"]["attempt"] == 2
        assert "flaky first call" in steps["boom"]["attempt_errors"]
        assert rec2["stage_retry"]["node_id"] == "boom"

    def test_retry_accumulates_attempt_across_repeated_retries(self, client):
        tc, app = client
        run_id, _ = _start_failed_run(tc)
        # make boom fail again on the retry: poison the counter so the next call is still "first"
        Flaky676Node._calls["boom"] = 0
        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers())
        assert r.status_code == 200
        assert r.json()["attempt"] == 2
        rec2 = _wait_terminal(tc, run_id)
        assert rec2["status"] == "failed"
        assert rec2["steps"][-1]["attempt"] == 2

        Flaky676Node._calls["boom"] = 1  # next call = 2 → flaky succeeds
        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers())
        assert r.status_code == 200
        assert r.json()["attempt"] == 3
        rec3 = _wait_terminal(tc, run_id)
        assert rec3["status"] == "success"
        steps = {s["node_id"]: s for s in rec3["steps"]}
        assert steps["boom"]["attempt"] == 3

    def test_retry_independent_branch_not_reexecuted(self, client):
        tc, app = client
        run_id, _ = _start_failed_run(tc, BRANCH_WF)
        assert Count676Node._calls.get("side") == 1
        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers())
        assert r.status_code == 200, r.text
        assert r.json()["snapshot_steps"] == 2  # up + side (independent branch) reused
        rec2 = _wait_terminal(tc, run_id)
        assert rec2["status"] == "success"
        assert Count676Node._calls.get("side") == 1  # branch not double-paid
        assert Flaky676Node._calls.get("boom") == 2

    def test_retry_on_running_run_409(self, client):
        tc, app = client
        registry = app.state.run_registry
        registry._runs["run_676_live"] = {
            "run_id": "run_676_live",
            "status": "running",
            "steps": [],
            "workflow_def": WF_DEF,
        }
        r = tc.post("/api/runs/run_676_live/stages/boom/retry", headers=_headers())
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "not_terminal"

    def test_retry_stage_not_failed_409(self, client):
        tc, app = client
        run_id, _ = _start_failed_run(tc)
        r = tc.post(f"/api/runs/{run_id}/stages/up/retry", headers=_headers())
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "stage_not_failed"

    def test_retry_unknown_run_404(self, client):
        tc, app = client
        r = tc.post("/api/runs/run_676_ghost/stages/boom/retry", headers=_headers())
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "not_found"

    def test_retry_unknown_stage_409(self, client):
        tc, app = client
        run_id, _ = _start_failed_run(tc)
        r = tc.post(f"/api/runs/{run_id}/stages/ghost/retry", headers=_headers())
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "stage_not_failed"

    def test_retry_service_key_in_scope(self, monkeypatch, client):
        tc, app = client
        monkeypatch.setenv("FUSION_COWORK_SERVICE_KEY", SVC_KEY)
        run_id, _ = _start_failed_run(tc)
        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers(SVC_KEY))
        assert r.status_code == 200, r.text
        _wait_terminal(tc, run_id)
