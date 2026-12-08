# issue #738: task-efficiency integration — requirement-level work items
# spanning runs, with acceptance write-back. Store semantics (attach dedupe,
# acceptance enum, persistence), deterministic bill from receipts (attempts
# summed, rework included, failed runs retained, estimates never paid cost),
# and the HTTP surface (create/attach/acceptance/bill).

import time

import pytest

from fusion_cowork.engine.node import (
    BaseNode,
    NodeCategory,
    NodeRegistry,
    NodeResult,
    NodeStatus,
    register_node,
)
from fusion_cowork.nodes import import_all_nodes
from fusion_cowork.server.work_items import ACCEPTANCE_OUTCOMES, WorkItemStore, build_bill

import_all_nodes()

logger = __import__("logging").getLogger(__name__)

STATIC_KEY = "test-key-738"


@register_node
class Count738Node(BaseNode):
    name = "count_738"
    display_name = "Count738"
    category = NodeCategory.LOGIC
    description = "test-only: always succeeds"
    _calls: dict = {}

    async def execute(self, inputs: dict) -> NodeResult:
        nid = self.id
        n = Count738Node._calls.get(nid, 0) + 1
        Count738Node._calls[nid] = n
        return NodeResult(status=NodeStatus.SUCCESS, data={"calls": n}, summary="count ok")


@pytest.fixture(autouse=True)
def _reset_counters():
    NodeRegistry.register(Count738Node, force=True)
    Count738Node._calls = {}
    yield
    Count738Node._calls = {}


WF_DEF = {
    "name": "wf-738",
    "nodes": [{"id": "n1", "name": "count_738", "config": {}}],
    "edges": [],
}


class TestWorkItemStore:
    def test_create_get_list_roundtrip(self, tmp_path):
        path = tmp_path / "work_items.json"
        store = WorkItemStore(path)
        item = store.create("修复 Excel 导出金额格式", source="factory", run_ids=["run_a"])
        assert item["work_item_id"].startswith("WI-")
        assert item["status"] == "open"
        assert item["acceptance"] is None
        # persistence round-trip — a fresh instance sees the same item
        store2 = WorkItemStore(path)
        assert store2.get(item["work_item_id"])["title"] == "修复 Excel 导出金额格式"
        assert [i["work_item_id"] for i in store2.list()] == [item["work_item_id"]]

    def test_attach_run_dedupes(self, tmp_path):
        store = WorkItemStore(tmp_path / "wi.json")
        item = store.create("t")
        wid = item["work_item_id"]
        assert store.attach_run(wid, "run_1")["runs"] == ["run_1"]
        assert store.attach_run(wid, "run_1")["runs"] == ["run_1"]
        assert store.attach_run(wid, "run_2")["runs"] == ["run_1", "run_2"]
        assert store.attach_run("WI-missing", "run_x") is None

    def test_acceptance_enum_and_write_back(self, tmp_path):
        store = WorkItemStore(tmp_path / "wi.json")
        wid = store.create("t")["work_item_id"]
        assert store.record_acceptance(wid, "pr_merged") is None  # evidence-only outcome refused
        for outcome in ACCEPTANCE_OUTCOMES:
            updated = store.record_acceptance(wid, outcome, evidence="PR #1 green", accepted_by="owner")
            assert updated["acceptance"]["outcome"] == outcome
            assert updated["status"] == "accepted"
            assert updated["acceptance"]["accepted_at"]


def _rec(run_id, status, steps):
    return {"run_id": run_id, "status": status, "steps": steps}


def _step(node_id, display, attempt, tokens, status="success", spend=0.0):
    return {
        "node_id": node_id,
        "node_display_name": display,
        "node_name": display.lower(),
        "attempt": attempt,
        "status": status,
        "tokens": {"total_tokens": tokens, "prompt_tokens": tokens, "completion_tokens": 0},
        "output_data": {"spend_usd": spend} if spend else {},
    }


class TestBuildBill:
    def test_attempts_summed_rework_included(self):
        item = {"work_item_id": "WI-1", "runs": ["run_a"]}
        run_a = _rec(
            "run_a",
            "success",
            [
                _step("up", "定位问题", 1, 1600),
                _step("fix", "第一次修改", 1, 4800, status="failed"),
                _step("fix", "第一次修改", 2, 2200, spend=0.8),
            ],
        )
        bill = build_bill(item, {"run_a": run_a})
        rows = bill["rows"]
        assert [(r["stage"], r["attempt"], r["tokens"]) for r in rows] == [
            ("定位问题", 1, 1600),
            ("第一次修改", 1, 4800),
            ("第一次修改", 2, 2200),
        ]
        assert bill["totals"]["attempts"] == 3
        assert bill["totals"]["total_tokens"] == 8600
        assert bill["totals"]["spend_estimate"] == 0.8
        assert bill["totals"]["amounts_are_estimates"] is True
        assert bill["totals"]["paid"] is False
        # the failed attempt stays in the ledger — never netted away
        assert any(r["status"] == "failed" for r in rows)

    def test_failed_runs_retained_and_missing_rows(self):
        item = {"work_item_id": "WI-2", "runs": ["run_ok", "run_gone", "run_bad"]}
        records = {
            "run_ok": _rec("run_ok", "success", [_step("n1", "N1", 1, 100)]),
            "run_bad": _rec("run_bad", "failed", [_step("n1", "N1", 1, 50, status="failed")]),
        }
        bill = build_bill(item, records)
        assert bill["totals"]["failed_runs_retained"] == 1
        missing = [r for r in bill["rows"] if r["status"] == "missing"]
        assert [r["run_id"] for r in missing] == ["run_gone"]
        assert bill["totals"]["total_tokens"] == 150

    def test_acceptance_flips_paid(self):
        item = {
            "work_item_id": "WI-3",
            "runs": ["run_a"],
            "acceptance": {
                "outcome": "customer_accepted",
                "evidence": "客户验收记录",
                "accepted_by": "owner",
                "accepted_at": "t",
            },
        }
        bill = build_bill(item, {"run_a": _rec("run_a", "success", [_step("n1", "N1", 1, 100)])})
        assert bill["totals"]["paid"] is True
        assert bill["acceptance"]["outcome"] == "customer_accepted"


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


class TestWorkItemAPI:
    def test_create_requires_title(self, client):
        tc, _ = client
        r = tc.post("/api/work-items", json={"title": ""}, headers=_headers())
        assert r.status_code == 400

    def test_create_list_detail_and_bill(self, client):
        tc, _ = client
        r = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers())
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]
        rec = _wait_terminal(tc, run_id)
        assert rec["status"] == "success"

        r = tc.post(
            "/api/work-items",
            json={"title": "修复 Excel 导出金额格式", "source": "factory", "run_ids": [run_id]},
            headers=_headers(),
        )
        assert r.status_code == 201, r.text
        wid = r.json()["work_item_id"]

        listed = tc.get("/api/work-items", headers=_headers()).json()
        assert listed["count"] >= 1
        assert any(i["work_item_id"] == wid for i in listed["items"])

        detail = tc.get(f"/api/work-items/{wid}", headers=_headers()).json()
        assert detail["item"]["title"] == "修复 Excel 导出金额格式"
        assert detail["runs_missing"] == []
        assert detail["bill"]["schema"] == "work-item-bill/v1"
        assert detail["bill"]["rows"] and detail["bill"]["rows"][0]["run_id"] == run_id
        assert detail["bill"]["totals"]["amounts_are_estimates"] is True

    def test_attach_run_validates_cowork_surface(self, client):
        tc, _ = client
        wid = tc.post("/api/work-items", json={"title": "t"}, headers=_headers()).json()["work_item_id"]
        r = tc.post(f"/api/work-items/{wid}/runs", json={"run_id": "run_nonexistent"}, headers=_headers())
        assert r.status_code == 404
        r = tc.post("/api/runs", json={"workflow": WF_DEF, "name": WF_DEF["name"]}, headers=_headers())
        run_id = r.json()["run_id"]
        _wait_terminal(tc, run_id)
        r = tc.post(f"/api/work-items/{wid}/runs", json={"run_id": run_id}, headers=_headers())
        assert r.status_code == 200
        assert run_id in r.json()["runs"]

    def test_acceptance_write_back_enum_gate(self, client):
        tc, _ = client
        wid = tc.post("/api/work-items", json={"title": "t"}, headers=_headers()).json()["work_item_id"]
        # a green PR / pipeline is evidence only — never an outcome
        r = tc.post(
            f"/api/work-items/{wid}/acceptance",
            json={"outcome": "pr_merged", "evidence": "PR #1 green"},
            headers=_headers(),
        )
        assert r.status_code == 400
        r = tc.post(
            f"/api/work-items/{wid}/acceptance",
            json={"outcome": "customer_accepted", "evidence": "客户验收已记录", "accepted_by": "owner"},
            headers=_headers(),
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "accepted"
        assert body["acceptance"]["outcome"] == "customer_accepted"
        detail = tc.get(f"/api/work-items/{wid}", headers=_headers()).json()
        assert detail["bill"]["totals"]["paid"] is True
        assert detail["bill"]["acceptance"]["evidence"] == "客户验收已记录"

    def test_unknown_item_404(self, client):
        tc, _ = client
        assert tc.get("/api/work-items/WI-missing", headers=_headers()).status_code == 404
