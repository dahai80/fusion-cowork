# issue #827: generic cowork.dispatch — workflow registry (builtin templates),
# dispatch surface with trace_context passthrough, run status, fail-visible errors.

from __future__ import annotations

import json

import pytest

FIRST_BATCH = {"office_research_deck", "multi_step_research", "agent_team_dispatch"}


def test_builtin_registry_contains_first_batch():
    from fusion_cowork.templates.template_manager import TemplateManager

    ids = {t["id"] for t in TemplateManager().list_templates()}
    assert ids >= FIRST_BATCH


def test_multi_step_research_assembles_valid_workflow():
    from fusion_cowork.templates.template_manager import TemplateManager

    wf = TemplateManager().template_to_workflow("multi_step_research", {"query": "fusion mlx", "max_results": 5})
    assert wf is not None
    assert wf.validate() == []
    assert set(wf.nodes.keys()) == {"search", "page", "notes"}
    edge = next(e for e in wf.edges if e.source_id == "page" and e.target_id == "notes")
    assert edge.source_output == "content"
    assert edge.target_input == "data"


def test_agent_team_dispatch_assembles_valid_workflow():
    from fusion_cowork.templates.template_manager import TemplateManager

    wf = TemplateManager().template_to_workflow(
        "agent_team_dispatch",
        {
            "team": "research",
            "member": "lead",
            "task_title": "T",
            "task_desc": "D",
            "brief": "B",
            "mode": "run",
            "trace_context": {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"},
        },
    )
    assert wf is not None
    assert wf.validate() == []
    assert len(wf.nodes) == 1
    node = next(iter(wf.nodes.values()))
    assert node.name == "team_call"
    assert node.config.params["trace_context"] == {
        "work_item_id": "wi-1",
        "dispatch_id": "d-1",
        "brain_mode": "fast",
    }


@pytest.mark.asyncio
async def test_multi_step_research_run_empty_search_fails_visible(monkeypatch, tmp_path):
    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.engine.workflow import WorkflowEngine, WorkflowStatus
    from fusion_cowork.nodes.tools.tool_nodes import WebSearchNode
    from fusion_cowork.templates.template_manager import TemplateManager

    async def _empty(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"results": [], "result_count": 0}, summary="no results")

    monkeypatch.setattr(WebSearchNode, "execute", _empty)
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "0")
    monkeypatch.chdir(tmp_path)

    wf = TemplateManager().template_to_workflow("multi_step_research", {"query": "q", "max_results": 5})
    execution = await WorkflowEngine().execute(wf)
    assert execution.status != WorkflowStatus.SUCCESS
    page_step = next(s for s in execution.steps if s.node_id == "page")
    assert page_step.status == NodeStatus.FAILED
    assert page_step.error


@pytest.fixture
def dispatch_client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.nodes.tools.tool_nodes import WebSearchNode
    from fusion_cowork.server import web_api

    async def _empty(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"results": [], "result_count": 0}, summary="no results")

    monkeypatch.setattr(WebSearchNode, "execute", _empty)
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-827")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.delenv("FUSION_COWORK_WEB_URL", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    (templates_dir / "no_default_tpl.json").write_text(
        json.dumps(
            {
                "id": "no_default_tpl",
                "name": "No default",
                "description": "custom template with a required param",
                "category": "test",
                "params": {"type": "object", "properties": {"must": {"type": "string"}}},
                "workflow": {
                    "name": "No default",
                    "nodes": [
                        {"id": "n1", "name": "file_output", "config": {"params": {"file_name": "${param.must}"}}}
                    ],
                    "edges": [],
                },
            }
        ),
        encoding="utf-8",
    )
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
        templates_dir=templates_dir,
    )
    return TestClient(app)


DISPATCH_HEADERS = {"Authorization": "Bearer test-key-827"}


def test_dispatch_returns_202_with_events_url(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={
            "workflow_id": "multi_step_research",
            "params": {"query": "q", "max_results": 5},
            "trace_context": {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"},
        },
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["run_id"].startswith("run_")
    assert body["status"] in ("queued", "running")
    assert body["events_url"] == f"http://127.0.0.1:11461/api/runs/{body['run_id']}/events"
    detail = dispatch_client.get(f"/api/runs/{body['run_id']}", headers=DISPATCH_HEADERS).json()
    assert detail["trace_context"] == {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"}
    assert detail["source"] == "cowork-dispatch"


def test_dispatch_trailing_slash_web_url(dispatch_client, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_URL", "http://127.0.0.1:11461/")
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "multi_step_research", "params": {"query": "q", "max_results": 5}},
    )
    assert response.status_code == 202, response.text
    assert "//api/" not in response.json()["events_url"]


def test_dispatch_unknown_workflow_fails_visible(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "Office_Research_Deck", "params": {}},
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "unknown_workflow"


def test_dispatch_rejects_non_dict_trace_context(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "multi_step_research", "params": {"query": "q"}, "trace_context": "wi-1"},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "bad_request"


def test_dispatch_missing_template_params_rejected(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "no_default_tpl", "params": {}},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "params_missing"
