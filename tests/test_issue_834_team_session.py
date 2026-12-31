# issue #834: team_session resident workflow + /api/cowork/run/{run_id}/messages dispatch.
# Single Control Plane split: agent-studio owns the task store + conversation persistence;
# cowork executes each studio turn as a team_call workflow. The resident session is a
# template-backed run (template id team_session); follow-up messages start a new run bound
# to the session via labels (kind=team_session, session_run=<id>).

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

TEMPLATE_ID = "team_session"
HEADERS = {"Authorization": "Bearer test-key-834"}
BRIEF = {
    "objective": "Check the build",
    "output_format": "Build report",
    "tool_guidance": "Use the approved CI tools",
    "boundaries": "Read only",
    "token_budget": 1000,
    "concurrency": 1,
    "depth": 1,
}


def _team_session_template_registered():
    from fusion_cowork.templates.template_manager import TemplateManager

    return TemplateManager().get_template(TEMPLATE_ID)


def test_team_session_template_registered():
    tpl = _team_session_template_registered()
    assert tpl is not None
    assert tpl.get("workflow", {}).get("nodes")


def test_team_session_template_assembles_valid_workflow():
    from fusion_cowork.templates.template_manager import TemplateManager

    wf = TemplateManager().template_to_workflow(
        TEMPLATE_ID,
        {
            "team_id": "alpha-team",
            "message": "check the build",
            "member": "ci-bot",
            "task_title": "Build check",
            "mode": "run",
            "brief": BRIEF,
            "artifact_refs": ["ci/build.txt"],
            "trace_context": {"session_run": "run_x", "turn": 2},
        },
    )
    assert wf is not None
    assert wf.validate() == []
    node = next(iter(wf.nodes.values()))
    assert node.name == "team_call"
    assert node.config.params["team"] == "alpha-team"
    assert node.config.params["task_desc"] == "check the build"
    assert node.config.params["brief"] == BRIEF
    assert node.config.params["artifact_refs"] == ["ci/build.txt"]
    assert node.config.params["trace_context"] == {"session_run": "run_x", "turn": 2}


def test_team_session_missing_params_stay_literal_for_dispatch_gate():
    from fusion_cowork.templates.template_manager import TemplateManager

    wf = TemplateManager().template_to_workflow(TEMPLATE_ID, {})
    assert wf is not None
    assert "${param.team_id}" in json.dumps(wf.to_dict(), ensure_ascii=False)


def _seed_session(app, run_id="run_sess834aaa", workflow_id=TEMPLATE_ID, team="alpha-team"):
    record = {
        "run_id": run_id,
        "workflow_id": workflow_id,
        "workflow_name": "Team session",
        "status": "running",
        "steps": [],
        "labels": {"kind": "team_session"} if workflow_id == TEMPLATE_ID else {},
        "source": "team-session",
        "workflow_def": {
            "name": "Team session",
            "nodes": {
                "SESSION": {
                    "name": "team_call",
                    "config": {
                        "params": {
                            "team": team,
                            "member": "ci-bot",
                            "brief": BRIEF,
                            "artifact_refs": ["ci/build.txt"],
                            "trace_context": {"work_item_id": "wi-1"},
                            "requires_independent_review": True,
                        }
                    },
                },
            },
            "edges": [],
        },
        "message_input": {},
    }
    app.state.run_registry._runs[run_id] = record
    return record


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-834")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    monkeypatch.setattr(web_api.RunRegistry, "_execute", AsyncMock(return_value=None))
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app)


@pytest.mark.parametrize("resident_brief", [BRIEF, "old free text"])
def test_hosted_team_session_denies_turn_before_propagating_resident_context(client, monkeypatch, resident_brief):
    monkeypatch.setenv("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "fixture-local-key")
    sid = "run_sess834aaa"
    record = _seed_session(client.app, sid)
    record["workflow_def"]["nodes"]["SESSION"]["config"]["params"]["brief"] = resident_brief
    resp = client.post(f"/api/cowork/run/{sid}/messages", headers=HEADERS, json={"message": "check the build"})
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "managed_studio_requires_local"
    assert "ci/build.txt" not in resp.text
    assert list(client.app.state.run_registry._runs) == [sid]


def test_messages_route_unknown_run_404(client):
    resp = client.post("/api/cowork/run/run_missing/messages", headers=HEADERS, json={"message": "hi"})
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "not_found"


def test_messages_route_non_team_session_400(client):
    sid = "run_other834bb"
    _seed_session(client.app, sid, workflow_id="office_research_deck")
    resp = client.post(f"/api/cowork/run/{sid}/messages", headers=HEADERS, json={"message": "hi"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "not_a_team_session"


def test_messages_route_requires_message_400(client):
    sid = "run_sess834aaa"
    _seed_session(client.app, sid)
    resp = client.post(f"/api/cowork/run/{sid}/messages", headers=HEADERS, json={"message": "  "})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "bad_request"


def test_messages_route_team_id_required_when_unresolvable(client):
    sid = "run_noteam834c"
    _seed_session(client.app, sid, team="")
    resp = client.post(f"/api/cowork/run/{sid}/messages", headers=HEADERS, json={"message": "hi"})
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "managed_studio_requires_local"


def test_messages_route_body_team_id_cannot_enable_hosted_execution(client):
    sid = "run_sess834aaa"
    _seed_session(client.app, sid, team="stale-team")
    resp = client.post(
        f"/api/cowork/run/{sid}/messages", headers=HEADERS, json={"message": "go", "team_id": "fresh-team"}
    )
    assert resp.status_code == 403, resp.text
    assert list(client.app.state.run_registry._runs) == [sid]


def test_messages_service_key_in_scope(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "static-key-834")
    monkeypatch.setenv("FUSION_COWORK_SERVICE_KEY", "svc-key-834")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist", store_root=tmp_path / "workflows", space_data_dir=tmp_path / "spaces"
    )
    client = TestClient(app)
    resp = client.post(
        "/api/cowork/run/run_unknown/messages",
        headers={"Authorization": "Bearer svc-key-834"},
        json={"message": "hi"},
    )
    assert resp.status_code == 404, resp.text
