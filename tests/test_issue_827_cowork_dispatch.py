# issue #827: generic cowork.dispatch — workflow registry (builtin templates),
# dispatch surface with trace_context passthrough, run status, fail-visible errors.

from __future__ import annotations

import json

import httpx
import pytest

FIRST_BATCH = {"office_research_deck", "multi_step_research", "agent_team_dispatch"}
BRIEF = {
    "objective": "Research task",
    "output_format": "Notes",
    "tool_guidance": "Use approved tools",
    "boundaries": "Read only",
    "token_budget": 1000,
    "concurrency": 1,
    "depth": 1,
}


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
            "brief": BRIEF,
            "mode": "run",
            "blocked_by": ["task-1"],
            "artifact_refs": ["notes/source.txt"],
            "requires_independent_review": True,
            "trace_context": {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"},
        },
    )
    assert wf is not None
    assert wf.validate() == []
    assert len(wf.nodes) == 1
    node = next(iter(wf.nodes.values()))
    assert node.name == "team_call"
    assert node.config.params["brief"] == BRIEF
    assert node.config.params["blocked_by"] == ["task-1"]
    assert node.config.params["artifact_refs"] == ["notes/source.txt"]
    assert node.config.params["requires_independent_review"] is True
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
TEAM_PARAMS = {"team": "alpha", "member": "reader", "task_title": "Check fixture", "brief": BRIEF}


@pytest.mark.parametrize("brief", ["plain text", json.dumps(BRIEF)])
def test_web_team_brief_type_is_validated_before_enqueue(dispatch_client, brief):
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "agent_team_dispatch", "params": {**TEAM_PARAMS, "brief": brief}},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "invalid_workflow"
    assert not dispatch_client.app.state.run_registry._runs


def test_hosted_team_dispatch_is_denied_before_enqueue(dispatch_client, monkeypatch):
    monkeypatch.setenv("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "fixture-local-key")
    response = dispatch_client.post(
        "/api/dispatch",
        headers=DISPATCH_HEADERS,
        json={"workflow_id": "agent_team_dispatch", "params": TEAM_PARAMS},
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "managed_studio_requires_local"
    assert not dispatch_client.app.state.run_registry._runs


@pytest.mark.parametrize("brief", ["plain text", json.dumps(BRIEF)])
async def test_desk_dispatch_rejects_non_object_team_brief_before_enqueue(brief):
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    response = await rpc._handle_cowork_dispatch(
        {"workflow_id": "agent_team_dispatch", "params": {**TEAM_PARAMS, "brief": brief}}
    )
    assert response["code"] == "invalid_workflow"
    assert rpc._dispatch_registry is None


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


@pytest.fixture
def team_trace_submission(monkeypatch):
    calls = []
    base = "/v1/team-executions"
    receipt = {"execution_id": "exec-827", "status": "completed"}

    def handler(request):
        if request.method == "POST":
            assert request.url.path == base
            calls.append(json.loads(request.content))
            return httpx.Response(202, json=receipt)
        assert request.method == "GET" and request.url.path == f"{base}/exec-827/result"
        return httpx.Response(200, json=receipt)

    init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        init(self, *args, **kwargs)

    monkeypatch.setenv("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "team-test-key")
    monkeypatch.setenv("FUSION_AGENT_STUDIO_URL", "http://127.0.0.1:11442")
    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    return calls


async def _submit_team_call(**params):
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes
    from fusion_cowork.nodes.ecosystem.team_node import local_studio_access

    import_all_nodes()
    node = NodeRegistry.create("team_call", node_id="nt")
    node.config.params = {
        "team": "alpha",
        "member": "ba",
        "task_title": "T",
        "brief": BRIEF,
        "workflow_run_id": "wf-827",
        "stage_id": "nt",
        **params,
    }
    with local_studio_access(True):
        return await node.execute({})


@pytest.mark.asyncio
async def test_team_call_submission_carries_trace_context(team_trace_submission):
    trace = {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"}
    res = await _submit_team_call(trace_context=trace)
    assert res.status.value == "success"
    assert len(team_trace_submission) == 1
    assert team_trace_submission[0]["trace_context"] == trace
    assert team_trace_submission[0]["work_item_id"] == "wi-1"


@pytest.mark.asyncio
async def test_untraced_team_call_does_not_invent_trace_metadata(team_trace_submission):
    res = await _submit_team_call()
    assert res.status.value == "success"
    assert len(team_trace_submission) == 1
    assert team_trace_submission[0]["trace_context"] == {}
    assert team_trace_submission[0]["work_item_id"] == "wf-827"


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


async def test_desk_owner_socket_executes_team_with_authoritative_trace(team_trace_submission, monkeypatch):
    import asyncio
    import socket

    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    rpc._running = True
    engine = WorkflowEngine()
    monkeypatch.setattr(rpc, "_get_engine", lambda: engine)
    params = {
        "workflow_id": "agent_team_dispatch",
        "params": {**TEAM_PARAMS, "trace_context": {"stale": True}},
        "trace_context": {"work_item_id": "wi-9"},
    }
    request = {"jsonrpc": "2.0", "id": 1, "method": "cowork.dispatch", "params": params}
    untrusted = await rpc._dispatch(request)
    assert untrusted["result"]["code"] == "managed_studio_requires_local"

    server_socket, client_socket = socket.socketpair()
    reader, writer = await asyncio.open_unix_connection(sock=server_socket)
    client_reader, client_writer = await asyncio.open_unix_connection(sock=client_socket)
    connection = asyncio.create_task(rpc._handle_client(reader, writer))
    try:
        client_writer.write(json.dumps(request).encode() + b"\n")
        await client_writer.drain()
        response = json.loads(await asyncio.wait_for(client_reader.readline(), timeout=2))
        run_id = response["result"]["run_id"]
        await asyncio.wait_for(rpc._dispatch_registry._tasks[run_id], timeout=2)
        record = rpc._dispatch_registry.get(run_id)
        assert record["status"] == "success"
        assert record["trace_context"] == {"work_item_id": "wi-9"}
        assert team_trace_submission[0]["trace_context"] == {"work_item_id": "wi-9"}
    finally:
        client_writer.close()
        await client_writer.wait_closed()
        await asyncio.wait_for(connection, timeout=2)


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
