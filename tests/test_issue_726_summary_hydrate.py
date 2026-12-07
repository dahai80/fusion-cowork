"""issue #726: terminal runs survive daemon restart as retryable state — run_summaries now
carries workflow_def + capped per-step outputs; a run missing from the in-memory registry
(post-restart) is lazily hydrated from its summary row so stage retry / resume_from / rewind
keep working instead of 404ing and forcing a full pipeline relaunch (duplicate LLM spend)."""

from __future__ import annotations

import json
import logging
import time

import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.nodes import import_all_nodes

import_all_nodes()

logger = logging.getLogger(__name__)

STATIC_KEY = "test-key-726"


@register_node
class Count726Node(BaseNode):
    name = "count_726"
    display_name = "Count726"
    category = NodeCategory.LOGIC
    description = "test-only: always succeeds, counts calls per node_id"
    _calls: dict = {}

    async def execute(self, inputs: dict) -> NodeResult:
        nid = self.id
        n = Count726Node._calls.get(nid, 0) + 1
        Count726Node._calls[nid] = n
        return NodeResult(status=NodeStatus.SUCCESS, data={"calls": n}, summary="count ok")


@register_node
class Deny726Node(BaseNode):
    name = "deny_726"
    display_name = "Deny726"
    category = NodeCategory.LOGIC
    description = "test-only: always fails"
    _calls: dict = {}

    async def execute(self, inputs: dict) -> NodeResult:
        nid = self.id
        n = Deny726Node._calls.get(nid, 0) + 1
        Deny726Node._calls[nid] = n
        if n == 1:
            return NodeResult(status=NodeStatus.FAILED, error="deny_726 boom", summary="deny")
        return NodeResult(status=NodeStatus.SUCCESS, data={"calls": n}, summary="deny ok")


@pytest.fixture(autouse=True)
def _reset_counters():
    NodeRegistry.register(Count726Node, force=True)
    NodeRegistry.register(Deny726Node, force=True)
    Count726Node._calls = {}
    Deny726Node._calls = {}
    yield
    Count726Node._calls = {}
    Deny726Node._calls = {}


WF_DEF = {
    "name": "wf-726",
    "nodes": [
        {"id": "up", "name": "count_726", "config": {}},
        {"id": "boom", "name": "deny_726", "config": {}},
        {"id": "down", "name": "count_726", "config": {}},
    ],
    "edges": [
        {"source_id": "up", "target_id": "boom"},
        {"source_id": "boom", "target_id": "down"},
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


def _headers():
    return {"Authorization": f"Bearer {STATIC_KEY}"}


def _wait_terminal(tc, run_id, timeout=8.0):
    for _ in range(int(timeout * 20)):
        r = tc.get(f"/api/runs/{run_id}", headers=_headers())
        if r.status_code == 200 and r.json()["status"] not in ("running", "pending"):
            return r.json()
        time.sleep(0.05)
    raise AssertionError("run not terminal within timeout")


def _start_failed_run(tc):
    r = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers())
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    rec = _wait_terminal(tc, run_id)
    assert rec["status"] == "failed", rec
    return run_id


def _simulate_restart(app, run_id):
    # drop the in-memory registry entry — summary row stays on disk (post-restart state)
    registry = app.state.run_registry
    registry._runs.pop(run_id, None)
    registry._tasks.pop(run_id, None)
    assert registry.get(run_id) is not None  # summary fallback still serves GET


class TestSummaryPersistence:
    def test_summary_carries_workflow_def_and_outputs(self, client):
        tc, app = client
        run_id = _start_failed_run(tc)
        store = app.state.run_registry.run_store
        row = store.load_summary(run_id)
        assert row is not None
        wf_def = row.get("workflow_def") or {}
        assert isinstance(wf_def, dict) and wf_def.get("nodes"), wf_def
        steps = row.get("steps") or []
        by_id = {s["node_id"]: s for s in steps}
        assert by_id["up"]["status"] == "success"
        assert by_id["up"].get("output_data") == {"calls": 1}
        assert by_id["boom"]["status"] == "failed"
        assert "deny_726 boom" in str(by_id["boom"].get("error") or "")

    def test_schema_v5_migration_preserves_rows(self, client, tmp_path):
        tc, app = client
        run_id = _start_failed_run(tc)
        store = app.state.run_registry.run_store
        path = store._path
        store.close()
        # downgrade the version marker: reopening must run the v5 backfill without data loss
        import sqlite3

        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
        conn.close()
        from fusion_cowork.engine.run_persistence import RunStateStore

        store2 = RunStateStore(path=path)
        row = store2.load_summary(run_id)
        assert row is not None
        assert (row.get("workflow_def") or {}).get("nodes"), "workflow_def must survive reopen"
        store2.close()

    def test_output_truncation_flags_oversized_outputs(self, tmp_path):
        from fusion_cowork.engine.run_persistence import RunStateStore

        store = RunStateStore(path=tmp_path / "t.db")
        big = {"blob": "x" * 20000}
        store.save_summary(
            {
                "run_id": "run_trunc",
                "status": "failed",
                "workflow_def": WF_DEF,
                "steps": [{"node_id": "n1", "node_name": "count_726", "status": "success", "output_data": big}],
            }
        )
        row = store.load_summary("run_trunc")
        s = (row.get("steps") or [])[0]
        assert s.get("output_data") == {}
        assert s.get("output_truncated") is True
        store.close()


class TestPostRestartRetry:
    def test_stage_retry_works_after_registry_flush(self, client):
        tc, app = client
        run_id = _start_failed_run(tc)
        assert Count726Node._calls.get("up") == 1
        _simulate_restart(app, run_id)

        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["run_id"] == run_id
        assert body["retried_stage"] == "boom"
        rec2 = _wait_terminal(tc, run_id)
        assert rec2["status"] == "success"
        # upstream replayed from the summary snapshot, NOT re-executed (no duplicate spend)
        assert Count726Node._calls.get("up") == 1
        assert Deny726Node._calls.get("boom") == 2
        assert Count726Node._calls.get("down") == 1

    def test_resume_from_works_after_registry_flush(self, client):
        tc, app = client
        run_id = _start_failed_run(tc)
        _simulate_restart(app, run_id)
        r = tc.post(f"/api/runs/{run_id}/resume-from", json={"node_id": "boom"}, headers=_headers())
        assert r.status_code == 200, r.text
        new_id = r.json()["run_id"]
        assert new_id != run_id
        rec = _wait_terminal(tc, new_id)
        assert rec["status"] == "success"  # via proper resume, not 404
        assert Count726Node._calls.get("up") == 1  # snapshot replay, no re-execution

    def test_legacy_summary_without_outputs_reexecutes_upstream(self, client):
        tc, app = client
        run_id = _start_failed_run(tc)
        # rewrite the summary row in pre-v5 shape (steps without output_data key)
        store = app.state.run_registry.run_store
        with store._lock:
            store._conn.execute(
                "UPDATE run_summaries SET steps = ? WHERE run_id = ?",
                (
                    json.dumps(
                        [
                            {"node_id": "up", "node_name": "count_726", "status": "success"},
                            {"node_id": "boom", "node_name": "deny_726", "status": "failed", "error": "deny"},
                        ]
                    ),
                    run_id,
                ),
            )
            store._conn.commit()
        _simulate_restart(app, run_id)
        r = tc.post(f"/api/runs/{run_id}/stages/boom/retry", headers=_headers())
        assert r.status_code == 200, r.text
        rec2 = _wait_terminal(tc, run_id)
        assert rec2["status"] == "success"
        # legacy steps carry no persisted outputs — upstream honestly re-executes
        assert Count726Node._calls.get("up") == 2

    def test_unknown_run_still_404(self, client):
        tc, app = client
        r = tc.post("/api/runs/run_726_ghost/stages/boom/retry", headers=_headers())
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "not_found"

    def test_get_fallback_still_serves_after_flush(self, client):
        tc, app = client
        run_id = _start_failed_run(tc)
        _simulate_restart(app, run_id)
        r = tc.get(f"/api/runs/{run_id}", headers=_headers())
        assert r.status_code == 200
        assert r.json()["status"] == "failed"
