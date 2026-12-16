# issue #751: attribution records need a consumer — the failure signal is routed,
# not just recorded. (1) The attribution record (attribution/v1, issue #737) persists
# with the terminal summary (schema v7) so it survives a daemon restart. (2) The
# runs list carries a compact routable digest. (3) POST /api/work-items/from-run
# opens a pre-filled work item on the root node — deterministic routing (record
# fields only, no LLM), node_id override must stay inside the blast radius.

import json
import sqlite3
import time

import pytest

from fusion_cowork.engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    register_node,
)
from fusion_cowork.engine.run_persistence import SCHEMA_VERSION, RunStateStore
from fusion_cowork.nodes import import_all_nodes
from fusion_cowork.server.web_api import _attribution_digest

import_all_nodes()

STATIC_KEY = "test-key-751"


@register_node
class Fail751Node(BaseNode):
    name = "fail_751"
    display_name = "Fail751"
    category = NodeCategory.LOGIC
    description = "test-only: always fails"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.FAILED, error="upstream exploded (751)")


@register_node
class Echo751Node(BaseNode):
    name = "echo_751"
    display_name = "Echo751"
    category = NodeCategory.LOGIC
    description = "test-only: always succeeds"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True})


WF_DEF = {
    "name": "wf-751",
    "nodes": [
        {"id": "n1", "name": "fail_751", "config": {}},
        {"id": "n2", "name": "echo_751", "config": {}},
    ],
    "edges": [{"source_id": "n1", "target_id": "n2"}],
}

WF_OK_DEF = {
    "name": "wf-751-ok",
    "nodes": [{"id": "n1", "name": "echo_751", "config": {}}],
    "edges": [],
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.server import web_api

    # order-independence: other test files clear the registry without restore —
    # re-register the test nodes defensively (same pattern as test_issue_594)
    if NodeRegistry.get("fail_751") is None:
        NodeRegistry.register(Fail751Node)
    if NodeRegistry.get("echo_751") is None:
        NodeRegistry.register(Echo751Node)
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


class TestSchemaV8:
    def test_fresh_db_and_pins(self, tmp_path):
        store = RunStateStore(tmp_path / "rs.db")
        cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(run_summaries)").fetchall()}
        assert "attribution" in cols
        assert "trace_id" in cols
        assert SCHEMA_VERSION == 8
        store.close()

    def test_v6_db_migrates_idempotent(self, tmp_path):
        p = tmp_path / "v6.db"
        conn = sqlite3.connect(str(p))
        conn.executescript(
            """
            CREATE TABLE run_states (
                run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL DEFAULT '',
                workflow_name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'running',
                paused_reason TEXT NOT NULL DEFAULT '', workflow_def TEXT NOT NULL DEFAULT '{}',
                steps TEXT NOT NULL DEFAULT '[]', directives TEXT NOT NULL DEFAULT '[]',
                memory INTEGER NOT NULL DEFAULT 1, space_id TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '', labels TEXT NOT NULL DEFAULT '{}',
                budget TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE run_summaries (
                run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL DEFAULT '',
                workflow_name TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
                labels TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT '',
                error TEXT, steps TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL DEFAULT 0, started_at REAL NOT NULL DEFAULT 0,
                finished_at REAL NOT NULL DEFAULT 0, space_id TEXT NOT NULL DEFAULT '',
                workflow_def TEXT NOT NULL DEFAULT '{}'
            );
            INSERT INTO run_summaries (run_id, status) VALUES ('run_v6', 'failed');
            """
        )
        conn.execute("PRAGMA user_version = 6")
        conn.commit()
        conn.close()
        store = RunStateStore(p)
        s = store.load_summary("run_v6")
        assert s["status"] == "failed"
        assert s["attribution_record"] == {}
        store.close()

    def test_summary_roundtrips_attribution_record(self, tmp_path):
        store = RunStateStore(tmp_path / "rs.db")
        rec = {
            "run_id": "run_a751",
            "workflow_id": "wf_1",
            "workflow_name": "t751",
            "status": "failed",
            "created_at": time.time() - 10,
            "started_at": time.time() - 10,
            "finished_at": time.time(),
            "steps": [],
            "attribution_record": {"schema": "attribution/v1", "root": "n1", "root_name": "Fail"},
        }
        store.save_summary(rec)
        s = store.load_summary("run_a751")
        assert s["attribution_record"]["root"] == "n1"
        assert s["attribution_record"]["schema"] == "attribution/v1"
        store.close()


class TestDigest:
    def test_digest_from_record_fields(self):
        rec = {
            "attribution_record": {
                "root": "n1",
                "root_name": "Fail",
                "root_failure_class": "tool_error",
                "root_error": "x" * 500,
                "downstream_affected": ["n2", "n3"],
                "upstream_healthy": True,
            }
        }
        d = _attribution_digest(rec)
        assert d["root_node_id"] == "n1"
        assert d["root_node_name"] == "Fail"
        assert d["failure_class"] == "tool_error"
        assert len(d["error"]) == 200
        assert d["downstream_count"] == 2
        assert d["upstream_healthy"] is True

    def test_digest_none_without_record(self):
        assert _attribution_digest({}) is None
        assert _attribution_digest({"attribution_record": None}) is None
        assert _attribution_digest({"attribution_record": "junk"}) is None


class TestRouting:
    def test_failed_run_list_digest_and_detail_record(self, client):
        tc, _ = client
        r = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers())
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]
        rec = _wait_terminal(tc, run_id)
        assert rec["status"] == "failed"
        assert rec["attribution_record"]["root"] == "n1"

        listed = tc.get("/api/runs", headers=_headers()).json()
        row = next(x for x in listed["runs"] if x["run_id"] == run_id)
        assert row["attribution"]["root_node_id"] == "n1"
        assert row["attribution"]["root_node_name"] == "fail_751"
        assert row["attribution"]["downstream_count"] >= 1

    def test_from_run_opens_prefilled_work_item(self, client):
        tc, _ = client
        run_id = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers()).json()[
            "run_id"
        ]
        _wait_terminal(tc, run_id)
        r = tc.post("/api/work-items/from-run", json={"run_id": run_id}, headers=_headers())
        assert r.status_code == 201, r.text
        item = r.json()
        assert item["source"] == "attribution"
        assert "fail_751" in item["title"]
        assert item["runs"] == [run_id]
        assert item["evidence"]["target_node"] == "n1"
        assert item["evidence"]["from_attribution"]["root"] == "n1"

    def test_from_run_node_override_must_be_in_blast_radius(self, client):
        tc, _ = client
        run_id = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers()).json()[
            "run_id"
        ]
        _wait_terminal(tc, run_id)
        ok = tc.post("/api/work-items/from-run", json={"run_id": run_id, "node_id": "n2"}, headers=_headers())
        assert ok.status_code == 201
        assert ok.json()["evidence"]["target_node"] == "n2"
        bad = tc.post("/api/work-items/from-run", json={"run_id": run_id, "node_id": "nX"}, headers=_headers())
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "node_not_in_blast_radius"

    def test_from_run_requires_attribution_and_existing_run(self, client):
        tc, _ = client
        r = tc.post("/api/work-items/from-run", json={"run_id": "run_missing"}, headers=_headers())
        assert r.status_code == 404
        run_id = tc.post(
            "/api/runs", json={"workflow": WF_OK_DEF, "name": WF_OK_DEF["name"]}, headers=_headers()
        ).json()["run_id"]
        _wait_terminal(tc, run_id)
        r = tc.post("/api/work-items/from-run", json={"run_id": run_id}, headers=_headers())
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "no_attribution"

    def test_from_run_requires_run_id(self, client):
        tc, _ = client
        r = tc.post("/api/work-items/from-run", json={}, headers=_headers())
        assert r.status_code == 400


class TestPostRestart:
    def test_hydrated_record_carries_attribution(self, tmp_path):
        from fusion_cowork.server.web_api import RunRegistry

        store = RunStateStore(tmp_path / "rs.db")
        store.save_summary(
            {
                "run_id": "run_h751",
                "workflow_id": "wf_1",
                "workflow_name": "t751",
                "status": "failed",
                "created_at": time.time() - 10,
                "started_at": time.time() - 10,
                "finished_at": time.time(),
                "steps": [],
                "workflow_def": {"nodes": [], "edges": []},
                "attribution_record": {"schema": "attribution/v1", "root": "n1"},
            }
        )
        reg = RunRegistry.__new__(RunRegistry)
        reg._runs = {}
        reg.run_store = store
        rec = reg.get("run_h751")
        assert rec is not None
        assert rec["attribution_record"]["root"] == "n1"
        assert _attribution_digest(rec)["root_node_id"] == "n1"
        store.close()

    def test_json_payload_shapes(self, tmp_path):
        # evidence rides the store file intact (JSON round-trip)
        from fusion_cowork.server.work_items import WorkItemStore

        store = WorkItemStore(tmp_path / "wi.json")
        item = store.create("t", source="attribution", run_ids=["r1"], evidence={"from_attribution": {"root": "n1"}})
        raw = json.loads((tmp_path / "wi.json").read_text())
        assert raw[item["work_item_id"]]["evidence"]["from_attribution"]["root"] == "n1"
