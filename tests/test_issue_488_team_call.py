import json

import httpx
import pytest

from fusion_cowork.engine.node import NodeRegistry
from fusion_cowork.engine.permission_manager import HIGH_RISK_NODES
from fusion_cowork.nodes import import_all_nodes
from fusion_cowork.nodes.ecosystem.team_node import TeamCallNode, local_studio_access

import_all_nodes()

BASE = "/v1/team-executions"
BRIEF = {
    "objective": "Run workflow task",
    "output_format": "Report",
    "tool_guidance": "Use only approved tools",
    "boundaries": "Read only",
    "token_budget": 1000,
    "concurrency": 1,
    "depth": 1,
}


class _FakeTeamBoard:
    def __init__(self):
        self.tasks = {}
        self.submissions = []
        self.calls = []
        self.admission_error = None
        self.terminal = "completed"
        self.status_error = None
        self.summary = "shipped the PRD"
        self.artifact_refs = ["art-9"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "team-test-key"
        call = request.method, request.url.path
        self.calls.append(call)
        if call == ("POST", BASE):
            payload = json.loads(request.content)
            assert payload["schema"] == "team.execution.v1"
            if self.admission_error:
                status, category = self.admission_error
                return httpx.Response(status, json={"detail": {"failure_category": category}})
            assert not self.submissions, "must not submit twice"
            self.submissions.append(payload)
            self.tasks[payload["task_id"]] = "running"
            return self._receipt(202)
        ref = f"{BASE}/exec-1"
        task_id = self.submissions[0]["task_id"]
        if call == ("GET", ref):
            if self.status_error is not None:
                return httpx.Response(409, json={"detail": {"failure_category": self.status_error}})
            self.tasks[task_id] = self.terminal
        elif call == ("POST", f"{ref}/cancel"):
            assert self.tasks[task_id] == "running"
            self.tasks[task_id] = "cancelled"
        else:
            assert call == ("GET", f"{ref}/result")
            assert self.tasks[task_id] not in {"running", "cancelled"}
            return self._receipt(200, result={"summary": self.summary, "artifact_refs": self.artifact_refs})
        return self._receipt(200)

    def _receipt(self, code, **fields):
        task_id = self.submissions[0]["task_id"]
        return httpx.Response(
            code,
            json={
                "schema": "team.execution.v1",
                "execution_id": "exec-1",
                "task_id": task_id,
                "status": self.tasks[task_id],
                **fields,
            },
        )


@pytest.fixture
def board(monkeypatch):
    fake = _FakeTeamBoard()
    init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fake)
        init(self, *args, **kwargs)

    monkeypatch.setenv("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "team-test-key")
    monkeypatch.setenv("FUSION_AGENT_STUDIO_URL", "http://127.0.0.1:11442")
    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    with local_studio_access(True):
        yield fake


def _node(params: dict) -> TeamCallNode:
    n = NodeRegistry.create("team_call", node_id="nt")
    n.config.params = {"brief": BRIEF, "workflow_run_id": "wf-488", "stage_id": "nt", **params}
    return n


class TestTeamCallRun:
    async def test_run_completes_task_done(self, board):
        res = await _node({"team": "alpha", "member": "ba", "task_title": "Write PRD"}).execute({})
        assert res.status.value == "success"
        assert res.data["status"] == "completed"
        assert res.data["summary"] == "shipped the PRD"
        assert res.data["artifact_ref"] == "art-9"
        assert board.tasks == {res.data["task_id"]: "completed"}
        assert board.calls == [("POST", BASE), ("GET", f"{BASE}/exec-1"), ("GET", f"{BASE}/exec-1/result")]

    async def test_run_board_failed_fails_node(self, board):
        board.terminal = "failed"
        board.summary = "lint broke"
        res = await _node({"team": "alpha", "member": "ba", "task_title": "t"}).execute({})
        assert res.status.value == "failed"
        assert res.data["status"] == "failed"
        assert res.data["failure_category"] == "engine_failed"
        assert res.data["summary"] == "lint broke"
        assert board.tasks == {res.data["task_id"]: "failed"}

    async def test_blocked_by_mirror_forwarded(self, board):
        res = await _node(
            {"team": "alpha", "member": "ba", "task_title": "t", "blocked_by": ["task-9"], "artifact_refs": ["art-1"]}
        ).execute({})
        assert res.status.value == "success"
        assert board.submissions[0]["blocked_by"] == ["task-9"]
        assert board.submissions[0]["artifact_refs"] == ["art-1"]

    async def test_add_task_mode_denied_without_board_write(self, board):
        res = await _node({"mode": "add_task", "team": "alpha", "task_title": "mirror"}).execute({})
        assert res.status.value == "failed"
        assert "run only" in res.error
        assert board.calls == []
        assert board.tasks == {}

    async def test_run_member_mode_cannot_mutate_existing_task(self, board):
        board.tasks["task-77"] = "todo"
        res = await _node({"mode": "run_member", "team": "alpha", "member": "ba", "task_id": "task-77"}).execute({})
        assert res.status.value == "failed"
        assert "run only" in res.error
        assert board.calls == []
        assert board.tasks == {"task-77": "todo"}

    async def test_inputs_fallbacks(self, board):
        node = _node({"task_title": "from inputs", "member": "old"})
        res = await node.execute({"team": "alpha", "member": "ba", "blocked_by": ["t1"]})
        assert res.status.value == "success"
        assert board.submissions[0]["team"] == "alpha"
        assert board.submissions[0]["member"] == "ba"
        assert board.submissions[0]["blocked_by"] == ["t1"]


class TestTeamCallGuards:
    async def test_missing_managed_endpoint_fails_loud(self, board):
        board.admission_error = (405, "dependency_unavailable")
        res = await _node({"team": "alpha", "member": "ba", "task_title": "t"}).execute({})
        assert res.status.value == "failed"
        assert "team.execution.v1" in res.error
        assert res.data["failure_category"] == "dependency_unavailable"
        assert board.tasks == {}
        assert board.calls == [("POST", BASE)]

    async def test_paused_team_rejected_before_mutation(self, board):
        board.admission_error = (409, "conflict")
        res = await _node({"team": "alpha", "member": "ba", "task_title": "t"}).execute({})
        assert res.status.value == "failed"
        assert res.data["failure_category"] == "conflict"
        assert board.tasks == {}
        assert board.submissions == []
        assert board.calls == [("POST", BASE)]

    async def test_unknown_member_denial_leaves_board_unchanged(self, board):
        board.admission_error = (403, "denied")
        board.tasks["existing-task"] = "todo"
        res = await _node({"team": "alpha", "member": "ghost", "task_title": "t"}).execute({})
        assert res.status.value == "failed"
        assert res.data["failure_category"] == "denied"
        assert board.tasks == {"existing-task": "todo"}
        assert board.submissions == []
        assert board.calls == [("POST", BASE)]

    async def test_state_flip_midrun_preserves_task_and_reference(self, board):
        board.status_error = "conflict"
        res = await _node({"team": "alpha", "member": "ba", "task_title": "t"}).execute({})
        assert res.status.value == "failed"
        assert res.data["failure_category"] == "outcome_unknown"
        assert res.data["next_action"] == "reconcile"
        assert res.data["status_ref"] == f"{BASE}/exec-1"
        assert res.data["idempotency_key"] == board.submissions[0]["idempotency_key"]
        assert board.tasks == {res.data["task_id"]: "running"}
        assert board.calls == [("POST", BASE), ("GET", f"{BASE}/exec-1")]

    async def test_timeout_cancels_with_original_task_id(self, board):
        board.terminal = "running"
        res = await _node(
            {"team": "alpha", "member": "ba", "task_title": "t", "timeout": 0.15, "poll_interval": 0.05}
        ).execute({})
        assert res.status.value == "failed"
        assert res.data["status"] == "cancelled"
        assert res.data["failure_category"] == "cancelled"
        assert board.tasks == {res.data["task_id"]: "cancelled"}
        assert board.calls[-1] == ("POST", f"{BASE}/exec-1/cancel")
        assert sum(method == "POST" for method, _ in board.calls) == 2

    async def test_missing_team_fails_no_http(self, board):
        res = await _node({"member": "ba"}).execute({})
        assert res.status.value == "failed"
        assert "team" in res.error
        assert board.calls == []

    async def test_missing_member_fails(self, board):
        res = await _node({"team": "alpha", "task_title": "t"}).execute({})
        assert res.status.value == "failed"
        assert "member" in res.error
        assert board.calls == []

    async def test_missing_task_title_fails(self, board):
        res = await _node({"team": "alpha", "member": "ba"}).execute({})
        assert res.status.value == "failed"
        assert "task_title" in res.error
        assert board.calls == []

    async def test_run_member_denied_even_without_task_id(self, board):
        res = await _node({"mode": "run_member", "team": "alpha", "member": "ba"}).execute({})
        assert res.status.value == "failed"
        assert "run only" in res.error
        assert board.calls == []


class TestRegistration:
    def test_registered_and_aliases(self):
        assert NodeRegistry.get("team_call") is not None
        from fusion_cowork import NODE_NAME_ALIASES

        # i18n: user-facing
        assert NODE_NAME_ALIASES.get("团队调用") == "team_call"
        # i18n: user-facing
        assert NODE_NAME_ALIASES.get("团队任务") == "team_call"

    def test_high_risk(self):
        assert "team_call" in HIGH_RISK_NODES
