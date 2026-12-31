import json

import httpx
import pytest

from fusion_cowork.engine.node import NodeConfig
from fusion_cowork.nodes.ecosystem import team_node

BASE = "/v1/team-executions"
BRIEF = {
    "objective": "Check the fixture",
    "output_format": "Missing entries",
    "tool_guidance": "Read the approved fixture only",
    "boundaries": "No writes or network",
    "token_budget": 2000,
    "concurrency": 1,
    "depth": 1,
}


@pytest.fixture(autouse=True)
def local_execution():
    with team_node.local_studio_access(True):
        yield


def _node(monkeypatch, handler, **params):
    monkeypatch.setenv("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "synthetic-fixture")
    monkeypatch.setattr(
        team_node,
        "loopback_async_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
    )
    return team_node.TeamCallNode(
        config=NodeConfig(
            params={
                "team": "alpha",
                "member": "reader",
                "task_title": "Check fixture",
                "work_item_id": "wi-8",
                "workflow_run_id": "run-5",
                "stage_id": "check",
                "attempt_id": "a1",
                "brief": BRIEF,
                "poll_interval": 0.05,
                **params,
            }
        )
    )


def _reply(status, **fields):
    return httpx.Response(
        200,
        json={
            "schema": "team.execution.v1",
            "execution_id": "exe-1",
            "task_id": "task-1",
            "status_ref": f"{BASE}/exe-1",
            "status": status,
            **fields,
        },
    )


async def test_submit_preserves_structured_contract(monkeypatch):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        assert request.headers["x-api-key"] == "synthetic-fixture"
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["detail"] == "Compare against baseline"
            assert "description" not in payload
            assert payload["brief"] == BRIEF
            assert payload["member"] == "reader"
            assert payload["trace_context"] == {"trace_id": "t-8"}
            assert payload["artifact_refs"] == ["fixture/list.txt"]
            assert payload["blocked_by"] == ["previous"]
            assert payload["requires_independent_review"] is True
            return _reply("pending")
        if request.url.path.endswith("/result"):
            return _reply(
                "completed",
                summary="done",
                artifact_refs=["fixture/list.txt"],
                requires_independent_review=True,
                review_state="approved",
            )
        return _reply("completed")

    result = await _node(
        monkeypatch,
        handler,
        task_desc="Compare against baseline",
        trace_context={"trace_id": "t-8"},
        artifact_refs=["fixture/list.txt"],
        blocked_by=["previous"],
        requires_independent_review=True,
    ).execute({})
    assert calls[0] == ("POST", BASE)
    assert result.status.value == "success"
    assert result.data["artifact_ref"] == "fixture/list.txt"


@pytest.mark.parametrize("brief", ["plain string", {**BRIEF, "depth": True}, {**BRIEF, "depth": 4}])
async def test_invalid_brief_rejected_before_network(monkeypatch, brief):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    result = await _node(monkeypatch, handler, brief=brief).execute({})
    assert calls == []
    assert result.data["failure_category"] == "invalid_input"


async def test_timeout_cancels_original_execution(monkeypatch):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return _reply("cancelled" if request.url.path.endswith("/cancel") else "running")

    result = await _node(monkeypatch, handler, timeout=0.01).execute({})
    assert ("POST", f"{BASE}/exe-1/cancel") in calls
    assert calls.count(("POST", BASE)) == 1
    assert result.status.value == "failed"
    assert result.data["failure_category"] == "cancelled"


async def test_lost_submit_response_recovers_by_key_without_resubmitting(monkeypatch):
    submitted = []

    def handler(request):
        if request.method == "POST":
            submitted.append(json.loads(request.content))
            raise httpx.ReadTimeout("response lost", request=request)
        if request.url.path.endswith("/by-key"):
            assert request.url.params["idempotency_key"] == submitted[0]["idempotency_key"]
            return _reply("running")
        return _reply("done", result="legacy summary", artifact_ref="legacy/ref")

    result = await _node(monkeypatch, handler).execute({})
    assert len(submitted) == 1
    assert result.status.value == "success"
    assert result.data["summary"] == "legacy summary"
    assert result.data["artifact_ref"] == "legacy/ref"


async def test_old_studio_method_not_allowed_is_not_retried(monkeypatch):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(405)

    result = await _node(monkeypatch, handler).execute({})
    assert result.data["failure_category"] == "dependency_unavailable"
    assert calls == [("POST", BASE)]


async def test_workflow_retry_does_not_repost_on_unknown_outcome(monkeypatch):
    from fusion_cowork.engine.workflow import Workflow, WorkflowEngine

    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return _reply("unrecognized")

    node = _node(monkeypatch, handler)
    node.config.max_retries = 1
    node.config.retry_on_business_failure = True
    workflow = Workflow(name="Managed execution")
    workflow.add_node(node)
    execution = await WorkflowEngine().execute(workflow)
    assert calls == [("POST", BASE)]
    assert execution.steps[0].output_data["failure_category"] == "outcome_unknown"


async def test_hosted_workflow_cannot_use_local_studio_credential(monkeypatch):
    def handler(request):
        pytest.fail(f"Hosted workflow contacted Studio: {request.method}")

    node = _node(monkeypatch, handler)
    from fusion_cowork.engine.workflow import Workflow, WorkflowEngine
    from fusion_cowork.server.web_api import RunRegistry

    workflow = Workflow(name="Hosted fixture")
    workflow.add_node(node)
    run_id = "test-hosted-team-execution"
    registry = RunRegistry(WorkflowEngine())
    registry._runs[run_id] = {"memory": False}
    await registry._execute(run_id, workflow)
    assert registry._runs[run_id]["steps"][0]["output_data"]["failure_category"] == "denied"


async def test_unknown_status_fails_closed_and_keeps_reconciliation_id(monkeypatch):
    def handler(request):
        return _reply("finished_somehow")

    result = await _node(monkeypatch, handler).execute({})
    assert result.status.value == "failed"
    assert result.data["execution_id"] == "exe-1"
    assert result.data["failure_category"] == "outcome_unknown"
    assert result.data["next_action"] == "reconcile"


async def test_default_context_cannot_access_local_studio_credential(monkeypatch):
    import asyncio

    calls = []

    def handler(request):
        calls.append(request)
        return _reply("completed")

    node = _node(monkeypatch, handler)
    result = await asyncio.to_thread(lambda: asyncio.run(node.execute({})))
    assert result.data["failure_category"] == "denied"
    assert calls == []


async def test_default_edge_receipt_does_not_change_next_stage_identity_or_review(monkeypatch):
    from fusion_cowork.engine.workflow import Workflow, WorkflowEngine

    submissions = []

    def handler(request):
        if request.method == "POST":
            payload = json.loads(request.content)
            submissions.append(payload)
            return _reply("completed")
        return _reply("completed", requires_independent_review=False, review_state="approved")

    first = _node(monkeypatch, handler, task_id="first-task", idempotency_key="first-key")
    next_stage = _node(
        monkeypatch,
        handler,
        member="reviewer",
        task_id="review-task",
        idempotency_key="review-key",
        requires_independent_review=True,
    )
    workflow = Workflow(name="Ordered stages")
    workflow.add_node(first)
    workflow.add_node(next_stage)
    workflow.connect(first.id, next_stage.id)
    execution = await WorkflowEngine().execute(workflow)
    assert execution.status.value == "success"
    assert [
        (p["task_id"], p["idempotency_key"], p["member"], p["requires_independent_review"]) for p in submissions
    ] == [
        ("first-task", "first-key", "reader", False),
        ("review-task", "review-key", "reviewer", True),
    ]


@pytest.mark.parametrize("studio_status", ["awaiting_review", "outcome_unknown"])
async def test_managed_unresolved_outcome_blocks_continue_on_error(monkeypatch, studio_status):
    from fusion_cowork.engine.workflow import Workflow, WorkflowEngine

    submitted = []

    def handler(request):
        if request.method == "POST":
            submitted.append(json.loads(request.content)["member"])
        return _reply(studio_status)

    first = _node(monkeypatch, handler)
    first.config.continue_on_error = True
    downstream = _node(monkeypatch, handler, member="reviewer")
    workflow = Workflow(name="Review gate")
    workflow.add_node(first)
    workflow.add_node(downstream)
    workflow.connect(first.id, downstream.id)
    execution = await WorkflowEngine().execute(workflow)
    assert submitted == ["reader"]
    assert execution.steps[0].output_data["status"] == studio_status
    assert execution.status.value == "failed"


async def test_task_cancellation_returns_confirmed_original_receipt(monkeypatch):
    import asyncio

    polling = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/cancel"):
            return _reply("cancelling")
        if request.method == "POST":
            return _reply("running")
        if polling.is_set():
            return _reply("cancelled")
        polling.set()
        await asyncio.Event().wait()

    node = _node(monkeypatch, handler, poll_interval=30)
    job = asyncio.create_task(node.execute({}))
    await asyncio.wait_for(polling.wait(), timeout=1)
    job.cancel()
    result = await asyncio.wait_for(job, timeout=1)
    assert calls[-2:] == [("POST", f"{BASE}/exe-1/cancel"), ("GET", f"{BASE}/exe-1")]
    assert result.data["execution_id"] == "exe-1"
    assert result.data["task_id"] == "task-1"
    assert result.data["failure_category"] == "cancelled"


@pytest.mark.parametrize(
    ("studio_status", "workflow_status", "category"),
    [
        ("cancelled", "cancelled", "cancelled"),
        ("completed", "success", None),
        ("failed", "failed", "engine_failed"),
        ("outcome_unknown", "failed", "outcome_unknown"),
    ],
)
async def test_workflow_cancel_records_studio_cancellation_receipt(
    monkeypatch, studio_status, workflow_status, category
):
    import asyncio

    from fusion_cowork.engine.workflow import Workflow, WorkflowEngine

    polling = asyncio.Event()
    cancelling = asyncio.Event()
    release_receipt = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/cancel"):
            cancelling.set()
            await release_receipt.wait()
            return _reply(studio_status)
        if request.url.path.endswith("/result"):
            return _reply(studio_status)
        if request.method == "POST":
            return _reply("running")
        polling.set()
        await asyncio.Event().wait()

    workflow = Workflow(name="Cancellable managed stage")
    first = _node(monkeypatch, handler, timeout=30, poll_interval=30)
    first.config.continue_on_error = True
    first.config.max_retries = 1
    first.config.retry_on_business_failure = True
    workflow.add_node(first)
    if studio_status == "cancelled":
        downstream = _node(monkeypatch, handler, member="reviewer")
        workflow.add_node(downstream)
        workflow.connect(first.id, downstream.id)
    engine = WorkflowEngine()
    run_id = "exec-cancel-studio"
    job = asyncio.create_task(engine.execute(workflow, execution_id=run_id))
    try:
        await asyncio.wait_for(polling.wait(), timeout=1)
        assert engine.cancel(run_id)
        await asyncio.wait_for(cancelling.wait(), timeout=1)
        assert engine.cancel(run_id)
        release_receipt.set()
        execution = await asyncio.wait_for(job, timeout=1)
    finally:
        if not job.done():
            release_receipt.set()
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
    assert execution.status.value == workflow_status
    assert len(execution.steps) == 1
    data = execution.steps[0].output_data
    assert data["execution_id"] == "exe-1"
    assert data["task_id"] == "task-1"
    assert data["status_ref"] == f"{BASE}/exe-1"
    assert data["status"] == studio_status
    assert data["failure_category"] == category
    assert calls.count(("POST", BASE)) == 1
    assert calls.count(("POST", f"{BASE}/exe-1/cancel")) == 1


async def test_review_rejection_wins_race_with_result_read(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/result"):
            return _reply("failed", failure_category="engine_failed", review_state="rejected")
        return _reply("awaiting_review")

    result = await _node(monkeypatch, handler, requires_independent_review=True).execute({})
    assert result.data["status"] == "failed"
    assert result.data["review_state"] == "rejected"
    assert result.data["failure_category"] == "engine_failed"


@pytest.mark.parametrize("cli_path", ["template", "workflow_file"])
async def test_cli_resume_reconciles_original_managed_submission(cli_path, tmp_path, monkeypatch):
    from fusion_cowork import cli
    from fusion_cowork.engine.session import SessionStore
    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    store = SessionStore()
    engine = WorkflowEngine(session_store=store)
    monkeypatch.setattr(cli, "_get_engine", lambda: engine)
    requests = []
    payload = {}
    response_ready = False

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            payload.update(json.loads(request.content))
        if request.url.path.endswith("/by-key"):
            assert request.url.params["idempotency_key"] == payload["idempotency_key"]
            assert request.url.params["team"] == "alpha"
        return _reply(
            "completed" if response_ready else "awaiting_review",
            review_state="approved" if response_ready else "pending",
            summary="verified after review" if response_ready else "",
        )

    # Configure the synthetic Studio transport; the CLI itself must grant local access.
    _node(monkeypatch, handler)
    params = {"team": "alpha", "member": "reader", "task_title": "Check fixture", "brief": BRIEF}
    template = "agent_team_dispatch"
    path = tmp_path / "workflow.json"
    path.write_text(cli._get_template_mgr().template_to_workflow(template, params).to_json(), encoding="utf-8")

    async def run(session_id=""):
        with team_node.local_studio_access(False):
            if cli_path == "template":
                await cli._async_run_template(template, False, "", session_id, json.dumps(params))
            else:
                await cli._async_run_workflow_file(str(path), False, session_id)

    await run()
    session_id = store.list_sessions()[0].id
    original = store.resume(session_id)
    assert payload["workflow_run_id"] == original["execution_id"]
    assert payload["stage_id"] == "dispatch"
    assert original["steps_snapshot"][0]["output_data"]["status"] == "awaiting_review"
    original_key = payload["idempotency_key"]
    response_ready = True
    await run(session_id)
    assert requests.count(("POST", BASE)) == 1
    assert ("GET", f"{BASE}/by-key") in requests
    resumed = store.resume(session_id)
    assert resumed["execution_id"] == original["execution_id"]
    assert resumed["steps_snapshot"][0]["output_data"]["idempotency_key"] == original_key
    assert resumed["steps_snapshot"][0]["output_data"]["summary"] == "verified after review"
