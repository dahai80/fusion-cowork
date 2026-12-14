# issue #786-range: demand run settle leg — direct-source leads reach a terminal
# status when their bound run ends. Contract:
# - LeadStore: get_lead_by_run_id, update_lead accepts deliverable_path /
#   deliverable_sha256 / error / completed_at (migrated columns).
# - list_for_match excludes non-fresh statuses (running/approved/done/failed) —
#   the mail-rail classify pass must never clobber an executing or settled lead.
# - _settle_demand_run: success run -> lead done + deliverable fields from the
#   office_slides/office_document step output; failed run -> lead failed + error.
# - GET /api/demand/leads/{id}/deliverable streams the stored file bytes
#   (404 unknown lead, 409 no deliverable, 200 with Content-Disposition).
# - compose_deliverable_markdown: LLM compose with deterministic fallback.

from __future__ import annotations

import asyncio

import pytest

STATIC_KEY = "fc-web-test-settle"


@pytest.fixture
def store(tmp_path):
    from fusion_cowork.demand.store import LeadStore

    async def _make():
        s = LeadStore(str(tmp_path / "demand.db"))
        await s.connect()
        return s

    return _make()


def _run(store):
    return asyncio.get_event_loop().run_until_complete(store) if False else None


def test_get_lead_by_run_id(store):
    async def go():
        s = await store
        lead_id = await s.insert_lead({"title": "t", "description": "d", "source": "direct", "status": "running"})
        await s.update_lead(lead_id, {"run_id": "run_abc123"})
        found = await s.get_lead_by_run_id("run_abc123")
        assert found is not None and found["id"] == lead_id
        assert await s.get_lead_by_run_id("run_missing") is None

    asyncio.run(go())


def test_update_lead_accepts_settle_fields(store):
    async def go():
        s = await store
        lead_id = await s.insert_lead({"title": "t", "description": "d", "source": "direct"})
        await s.update_lead(
            lead_id,
            {
                "status": "done",
                "deliverable_path": "/tmp/lead-1/deck.pptx",
                "deliverable_sha256": "abc",
                "error": "",
                "completed_at": 1234.5,
            },
        )
        lead = await s.get_lead(lead_id)
        assert lead["status"] == "done"
        assert lead["deliverable_path"] == "/tmp/lead-1/deck.pptx"
        assert lead["deliverable_sha256"] == "abc"
        assert lead["completed_at"] == 1234.5

    asyncio.run(go())


def test_list_for_match_excludes_executing_and_settled(store):
    async def go():
        s = await store
        fresh = await s.insert_lead({"title": "fresh", "description": "d", "source": "mail"})
        running = await s.insert_lead({"title": "running", "description": "d", "source": "direct"})
        done = await s.insert_lead({"title": "done", "description": "d", "source": "direct"})
        failed = await s.insert_lead({"title": "failed", "description": "d", "source": "direct"})
        approved = await s.insert_lead({"title": "approved", "description": "d", "source": "direct"})
        await s.update_lead(running, {"status": "running"})
        await s.update_lead(done, {"status": "done"})
        await s.update_lead(failed, {"status": "failed"})
        await s.update_lead(approved, {"status": "approved"})
        ids = [ld["id"] for ld in await s.list_for_match()]
        assert fresh in ids
        assert running not in ids
        assert done not in ids
        assert failed not in ids
        assert approved not in ids

    asyncio.run(go())


def _make_record(run_id: str, status: str, output_path: str = "", error: str = ""):
    steps = []
    if output_path:
        steps.append(
            {
                "node_id": "gen",
                "node_name": "office_slides",
                "status": "success",
                "output_data": {"output_path": output_path, "sha256": "deadbeef"},
            }
        )
    return {
        "run_id": run_id,
        "workflow_name": "demand-lead-1",
        "status": status,
        "source": "demand",
        "steps": steps,
        "error": error,
    }


def test_settle_demand_run_success(store, tmp_path):
    from fusion_cowork.server.web_api import _settle_demand_run

    async def go():
        s = await store
        lead_id = await s.insert_lead({"title": "deck", "description": "rsi", "source": "direct"})
        await s.update_lead(lead_id, {"run_id": "run_ok1", "status": "running"})
        await _settle_demand_run(_make_record("run_ok1", "success", output_path="/tmp/x/deck.pptx"), s)
        lead = await s.get_lead(lead_id)
        assert lead["status"] == "done"
        assert lead["deliverable_path"] == "/tmp/x/deck.pptx"
        assert lead["deliverable_sha256"] == "deadbeef"
        assert lead["completed_at"] and lead["completed_at"] > 0

    asyncio.run(go())


def test_settle_demand_run_failure(store):
    from fusion_cowork.server.web_api import _settle_demand_run

    async def go():
        s = await store
        lead_id = await s.insert_lead({"title": "deck", "description": "rsi", "source": "direct"})
        await s.update_lead(lead_id, {"run_id": "run_bad1", "status": "running"})
        await _settle_demand_run(_make_record("run_bad1", "failed", error="boom"), s)
        lead = await s.get_lead(lead_id)
        assert lead["status"] == "failed"
        assert lead["error"] == "boom"
        assert not lead["deliverable_path"]

    asyncio.run(go())


def test_settle_demand_run_unknown_run_is_noop(store):
    from fusion_cowork.server.web_api import _settle_demand_run

    async def go():
        s = await store
        # must not raise
        await _settle_demand_run(_make_record("run_nobody", "success", output_path="/tmp/x.pptx"), s)

    asyncio.run(go())


@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine import PermissionManager, WorkflowEngine
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)
    db_path = str(tmp_path / "demand.db")
    eng = WorkflowEngine(permission_manager=PermissionManager())
    app = web_api.create_web_app(
        engine=eng,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
        demand_db_path=db_path,
        demand_catalog_path=str(tmp_path / "catalog.json"),
    )
    with TestClient(app) as tc:
        yield tc, db_path, tmp_path


def test_deliverable_endpoint_streams_file(api):
    tc, db_path, tmp_path = api
    from fusion_cowork.demand.store import LeadStore

    deck = tmp_path / "deck.pptx"
    deck.write_bytes(b"PK\x03\x04fakepptx")

    async def seed():
        s = LeadStore(db_path)
        await s.connect()
        lead_id = await s.insert_lead({"title": "deck", "description": "rsi", "source": "direct"})
        await s.update_lead(
            lead_id,
            {"status": "done", "run_id": "run_dl1", "deliverable_path": str(deck), "deliverable_sha256": "z"},
        )
        await s.close()
        return lead_id

    lead_id = asyncio.run(seed())
    res = tc.get(f"/api/demand/leads/{lead_id}/deliverable", headers=_auth())
    assert res.status_code == 200
    assert res.content == b"PK\x03\x04fakepptx"
    assert "presentationml" in res.headers.get("content-type", "")
    assert "attachment" in res.headers.get("content-disposition", "")


def test_deliverable_endpoint_guards(api):
    tc, db_path, tmp_path = api
    from fusion_cowork.demand.store import LeadStore

    async def seed():
        s = LeadStore(db_path)
        await s.connect()
        no_file = await s.insert_lead({"title": "nofile", "description": "d", "source": "direct"})
        await s.update_lead(no_file, {"status": "done", "deliverable_path": ""})
        await s.close()
        return no_file

    no_file = asyncio.run(seed())
    assert tc.get("/api/demand/leads/99999/deliverable", headers=_auth()).status_code == 404
    res = tc.get(f"/api/demand/leads/{no_file}/deliverable", headers=_auth())
    assert res.status_code == 409
    assert tc.get("/api/demand/leads/1/deliverable").status_code in (401, 403)


def test_compose_deliverable_markdown_llm_and_fallback():
    from fusion_cowork.demand.execute import build_lead_markdown, compose_deliverable_markdown

    lead = {"title": "RSI 洞察报告", "description": "包括优秀论文和最佳实践", "source": "direct"}

    class FakeClient:
        async def chat(self, model, messages, **kwargs):
            from fusion_cowork.ai.mlx_client import LLMResponse

            return LLMResponse(content="# RSI\n\n- slide body")

    async def fake_factory():
        return FakeClient()

    composed = asyncio.run(compose_deliverable_markdown(lead, client_factory=fake_factory))
    assert "RSI" in composed

    async def boom_factory():
        raise RuntimeError("gateway down")

    fallback = asyncio.run(compose_deliverable_markdown(lead, client_factory=boom_factory))
    assert fallback == build_lead_markdown(lead)


def test_demand_compose_node_llm_and_preset():
    from fusion_cowork.engine import NodeConfig, NodeStatus
    from fusion_cowork.nodes.demand.demand_nodes import DemandComposeNode

    node = DemandComposeNode(
        "compose", NodeConfig(params={"title": "T", "description": "D", "fallback_markdown": "# F"})
    )

    async def fake_compose(lead, **kwargs):
        return "# Composed body\n"

    from fusion_cowork.demand import execute as demand_execute

    original = demand_execute.compose_deliverable_markdown
    demand_execute.compose_deliverable_markdown = fake_compose
    try:
        res = asyncio.run(node.execute({}))
    finally:
        demand_execute.compose_deliverable_markdown = original
    assert res.status == NodeStatus.SUCCESS
    assert res.data["slides"] == "# Composed body\n"
    assert res.data["markdown"] == "# Composed body\n"
    assert res.data["content"] == "# Composed body\n"

    # preset short-circuits the LLM entirely (human-approved draft path)
    preset_node = DemandComposeNode(
        "compose", NodeConfig(params={"title": "T", "description": "D", "preset_markdown": "# Approved draft"})
    )
    res2 = asyncio.run(preset_node.execute({}))
    assert res2.status == NodeStatus.SUCCESS
    assert res2.data["slides"] == "# Approved draft"
    assert res2.summary and "preset" in res2.summary

    # empty description -> deterministic fallback body, still success
    empty_node = DemandComposeNode(
        "compose", NodeConfig(params={"title": "T", "description": "", "fallback_markdown": "# F"})
    )
    res3 = asyncio.run(empty_node.execute({}))
    assert res3.status == NodeStatus.SUCCESS
    assert res3.data["slides"] == "# F"


def _auth():
    return {"Authorization": f"Bearer {STATIC_KEY}"}
