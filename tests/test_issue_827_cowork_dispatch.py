# issue #827: generic cowork.dispatch — workflow registry (builtin templates),
# dispatch surface with trace_context passthrough, run status, fail-visible errors.

from __future__ import annotations

import json

import httpx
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


class _FakeTeamBoard827:
    def __init__(self):
        self.tasks: dict = {}
        self.next_id = 1
        self.add_task_calls: list = []

    def rpc(self, method: str, params: dict):
        if method == "teams.status":
            return {"state": "active", "tasks": {tid: dict(t) for tid, t in self.tasks.items()}}, None
        if method == "teams.add_task":
            self.add_task_calls.append(dict(params))
            tid = f"task-{self.next_id}"
            self.next_id += 1
            self.tasks[tid] = {"status": "todo", "summary": "", "artifact_refs": []}
            return {"task_id": tid, "status": "todo"}, None
        if method == "teams.run_member":
            tid = str(params.get("task_id", ""))
            self.tasks[tid]["status"] = "in_progress"
            return {"ok": True}, None
        return None, {"code": -32601, "message": f"method not found: {method}"}


def _board_handler827(board):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        result, error = board.rpc(str(body.get("method")), body.get("params") or {})
        payload: dict = {"jsonrpc": "2.0", "id": body.get("id")}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        return httpx.Response(200, json=payload)

    return handler


def _patch_transport827(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    orig_init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs.pop("transport", None)
        orig_init(self, *args, transport=transport, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)


@pytest.mark.asyncio
async def test_team_call_add_task_carries_trace_context(monkeypatch):
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()

    board = _FakeTeamBoard827()
    _patch_transport827(monkeypatch, _board_handler827(board))
    from fusion_cowork.engine.node import NodeRegistry

    node = NodeRegistry.create("team_call", node_id="nt")
    node.config.params = {
        "team": "alpha",
        "member": "ba",
        "mode": "add_task",
        "task_title": "T",
        "trace_context": {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"},
    }
    res = await node.execute({})
    assert res.status.value == "success"
    assert board.add_task_calls[0]["trace_context"] == {
        "work_item_id": "wi-1",
        "dispatch_id": "d-1",
        "brain_mode": "fast",
    }


@pytest.mark.asyncio
async def test_team_call_add_task_without_trace_context_leaves_payload_unchanged(monkeypatch):
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()

    board = _FakeTeamBoard827()
    _patch_transport827(monkeypatch, _board_handler827(board))
    from fusion_cowork.engine.node import NodeRegistry

    node = NodeRegistry.create("team_call", node_id="nt")
    node.config.params = {"team": "alpha", "member": "ba", "mode": "add_task", "task_title": "T"}
    res = await node.execute({})
    assert res.status.value == "success"
    assert "trace_context" not in board.add_task_calls[0]


@pytest.mark.asyncio
async def test_desk_workflows_lists_first_batch():
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    out = await rpc._handle_cowork_workflows_list({})
    ids = {w["workflow_id"] for w in out["workflows"]}
    assert ids >= FIRST_BATCH
    assert out["count"] == len(out["workflows"])
    entry = next(w for w in out["workflows"] if w["workflow_id"] == "multi_step_research")
    assert entry["name"]


@pytest.mark.asyncio
async def test_desk_dispatch_starts_background_run():
    from unittest.mock import AsyncMock, patch

    from fusion_cowork.server.desk_rpc import DeskRPCServer
    from fusion_cowork.server.web_api import RunRegistry

    rpc = DeskRPCServer()
    rpc._dispatch_registry = None
    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        out = await rpc._handle_cowork_dispatch(
            {
                "workflow_id": "multi_step_research",
                "params": {"query": "q", "max_results": 5},
                "trace_context": {"work_item_id": "wi-1"},
            }
        )
    assert out["run_id"].startswith("run_")
    assert out["status_method"] == "cowork.run.status"
    record = await rpc._handle_cowork_run_status({"run_id": out["run_id"]})
    assert record["run_id"] == out["run_id"]
    assert record["trace_context"] == {"work_item_id": "wi-1"}


@pytest.mark.asyncio
async def test_desk_dispatch_unknown_workflow():
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    out = await rpc._handle_cowork_dispatch({"workflow_id": "Office_Research_Deck", "params": {}})
    assert out["code"] == "unknown_workflow"


@pytest.mark.asyncio
async def test_desk_run_status_returns_deck_state(monkeypatch, tmp_path):
    from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    rid = "run_deckprobe01"
    store = CoworkRunStateStore(run_id=rid)
    await store.save(DeckJobState(job_id="j1", user_prompt="p", state=JobState.GATE_RESEARCH))

    rpc = DeskRPCServer()
    from unittest.mock import AsyncMock, patch

    from fusion_cowork.server.web_api import RunRegistry

    rpc._dispatch_registry = None
    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        started = await rpc._handle_cowork_dispatch(
            {"workflow_id": "multi_step_research", "params": {"query": "q", "max_results": 5}}
        )
    rid = started["run_id"]
    assert rid.startswith("run_")
    store = CoworkRunStateStore(run_id=rid)
    await store.save(DeckJobState(job_id="j1", user_prompt="p", state=JobState.GATE_RESEARCH))
    status = await rpc._handle_cowork_run_status({"run_id": rid})
    assert status["deck_state"] == "GATE_RESEARCH"


@pytest.mark.asyncio
async def test_desk_run_status_unknown_run():
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    out = await rpc._handle_cowork_run_status({"run_id": "run_missing0001"})
    assert out["code"] == "run_not_found"


def test_dispatch_malformed_custom_template_returns_400_invalid_workflow(dispatch_client, tmp_path):
    templates_dir = tmp_path / "templates"
    (templates_dir / "bad_edges_tpl.json").write_text(
        json.dumps(
            {
                "id": "bad_edges_tpl",
                "name": "Bad edges",
                "description": "custom template with malformed edge",
                "category": "test",
                "params": {"type": "object", "properties": {}},
                "workflow": {
                    "name": "Bad edges",
                    "nodes": [{"id": "n1", "name": "file_output", "config": {}}],
                    "edges": [{"source_id": "n1"}],
                },
            }
        ),
        encoding="utf-8",
    )
    response = dispatch_client.post(
        "/api/dispatch", headers=DISPATCH_HEADERS, json={"workflow_id": "bad_edges_tpl", "params": {}}
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_workflow"


def test_dispatch_service_key_in_scope(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "static-key-827")
    monkeypatch.setenv("FUSION_COWORK_SERVICE_KEY", "svc-key-827")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist", store_root=tmp_path / "workflows", space_data_dir=tmp_path / "spaces"
    )
    client = TestClient(app)
    response = client.post(
        "/api/dispatch",
        headers={"Authorization": "Bearer svc-key-827"},
        json={"workflow_id": "multi_step_research", "params": {"query": "q", "max_results": 5}},
    )
    assert response.status_code == 202, response.text


def test_dispatch_without_required_params_rejected(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch", headers=DISPATCH_HEADERS, json={"workflow_id": "multi_step_research", "params": {}}
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "params_missing"


def test_dispatch_oversized_trace_context_rejected(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={
            "workflow_id": "multi_step_research",
            "params": {"query": "q", "max_results": 5},
            "trace_context": {"blob": "x" * 10000},
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "bad_request"


def test_dispatch_params_trace_context_non_dict_rejected(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "agent_team_dispatch", "params": {"trace_context": "wi-1"}},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "bad_request"


def test_dispatch_body_trace_context_authoritative(dispatch_client):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={
            "workflow_id": "agent_team_dispatch",
            "params": {
                "team": "t",
                "member": "m",
                "task_title": "T",
                "trace_context": {"stale": True},
            },
            "trace_context": {"work_item_id": "wi-9"},
        },
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    detail = dispatch_client.get(f"/api/runs/{run_id}", headers=DISPATCH_HEADERS).json()
    assert detail["trace_context"] == {"work_item_id": "wi-9"}


@pytest.mark.asyncio
async def test_desk_run_status_glob_safe():
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    out = await rpc._handle_cowork_run_status({"run_id": "*"})
    assert out.get("code") == "run_not_found"
    assert "deck_state" not in out


@pytest.mark.asyncio
async def test_desk_dispatch_has_no_dead_events_url():
    from unittest.mock import AsyncMock, patch

    from fusion_cowork.server.desk_rpc import DeskRPCServer
    from fusion_cowork.server.web_api import RunRegistry

    rpc = DeskRPCServer()
    rpc._dispatch_registry = None
    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        out = await rpc._handle_cowork_dispatch(
            {"workflow_id": "multi_step_research", "params": {"query": "q", "max_results": 5}}
        )
    assert "events_url" not in out
    assert out["status_method"] == "cowork.run.status"
