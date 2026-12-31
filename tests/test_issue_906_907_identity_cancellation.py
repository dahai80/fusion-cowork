# issue #907: identity propagation + cascading cancellation for the deck
# pipeline (the #906 studio transport itself is covered by test_issue_823).
# CI-safe stubs: a canned ASGI app replays the studio /v1/roles/* submit-poll-
# result contract; a real async subprocess exercises the cancel escalation.

import asyncio

import httpx
import pytest

from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter, _headers
from fusion_cowork.deck_pipeline.adapters.studio_http import (
    RoleRunFailed,
    RoleRunTimeout,
    StudioHttpAdapter,
)


def _studio_app(timeline: list[str], result: dict, fail_payload: dict | None = None):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    state = {"polls": 0, "submit_headers": None, "submit_body": None, "cancel_requested": False}

    async def submit_endpoint(request: Request) -> JSONResponse:
        state["submit_headers"] = dict(request.headers)
        state["submit_body"] = await request.json()
        return JSONResponse({"run_id": "role-run-1", "role": "researcher", "status": "pending"}, status_code=202)

    async def status_endpoint(request: Request) -> JSONResponse:
        idx = min(state["polls"], len(timeline) - 1)
        state["polls"] += 1
        return JSONResponse({"run_id": "role-run-1", "status": timeline[idx]})

    async def result_endpoint(request: Request) -> JSONResponse:
        if fail_payload is not None:
            return JSONResponse({"run_id": "role-run-1", "status": "failed", "error": fail_payload})
        return JSONResponse({"run_id": "role-run-1", "status": "completed", "result": result})

    async def cancel_endpoint(request: Request) -> JSONResponse:
        state["cancel_requested"] = True
        return JSONResponse({"run_id": "role-run-1", "status": "cancelled", "cancelled": True})

    return (
        Starlette(
            routes=[
                Route("/v1/roles/researcher/runs", submit_endpoint, methods=["POST"]),
                Route("/v1/roles/visual-qa/runs", submit_endpoint, methods=["POST"]),
                Route("/v1/roles/runs/{run_id}", status_endpoint, methods=["GET"]),
                Route("/v1/roles/runs/{run_id}/result", result_endpoint, methods=["GET"]),
                Route("/v1/roles/runs/{run_id}/cancel", cancel_endpoint, methods=["POST"]),
            ]
        ),
        state,
    )


def _adapter(app, **kw) -> tuple[StudioHttpAdapter, dict]:
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://studio.test")
    defaults = dict(
        base_url="http://studio.test",
        trace_id="t-907",
        tenant_id="tenant-a",
        job_id="job-907",
        api_key="studio-key",
        transport=transport,
        poll_interval=0.01,
        role_timeout=5.0,
    )
    defaults.update(kw)
    defaults.pop("transport", None)
    adapter = StudioHttpAdapter(**defaults)
    adapter._client = client
    return adapter, {"client": client}


@pytest.mark.asyncio
async def test_researcher_submit_poll_result_maps_dossier():
    app, state = _studio_app(
        ["pending", "running", "completed"], {"dossier": {"citations": ["u1"]}, "total_tokens": 42}
    )
    adapter, bundle = _adapter(app)
    try:
        dossier, tokens = await adapter.run_researcher("job-907", "topic", ["gap-1"], tenant_id="tenant-a")
    finally:
        await bundle["client"].aclose()
    assert dossier == {"citations": ["u1"]}
    assert tokens == 42
    body = state["submit_body"]
    assert body == {"prompt": "topic", "gap_queries": ["gap-1"], "tenant_id": "tenant-a"}
    headers = {k.lower(): v for k, v in (state["submit_headers"] or {}).items()}
    assert headers.get("x-trace-id") == "t-907"
    assert headers.get("x-tenant-id") == "tenant-a"
    assert headers.get("x-job-id") == "job-907"
    assert headers.get("x-api-key") == "studio-key"


@pytest.mark.asyncio
async def test_role_failure_raises_role_run_failed():
    app, _ = _studio_app(["failed"], {}, fail_payload={"code": "ROLE_GATEWAY_UNAVAILABLE", "message": "no gateway"})
    adapter, bundle = _adapter(app)
    try:
        with pytest.raises(RoleRunFailed):
            await adapter.run_researcher("job-907", "topic")
    finally:
        await bundle["client"].aclose()


@pytest.mark.asyncio
async def test_poll_timeout_cancels_role_run():
    app, state = _studio_app(["running"], {})
    adapter, bundle = _adapter(app, role_timeout=0.05)
    try:
        with pytest.raises(RoleRunTimeout):
            await adapter.run_researcher("job-907", "topic")
    finally:
        await bundle["client"].aclose()
    assert state["cancel_requested"] is True


@pytest.mark.asyncio
async def test_cancelled_status_is_terminal():
    app, _ = _studio_app(["cancelled"], {})
    adapter, bundle = _adapter(app)
    try:
        with pytest.raises(RoleRunFailed) as exc_info:
            await adapter.run_researcher("job-907", "topic")
    finally:
        await bundle["client"].aclose()
    assert exc_info.value.error.get("code") == "ROLE_RUN_CANCELLED"


@pytest.mark.asyncio
async def test_visual_qa_fetches_render_images_via_fetcher():
    app, _ = _studio_app(["completed"], {"slide_assessments": {"s1": {"issues": ["crop"]}}, "total_tokens": 7})
    fetched: list[str] = []

    async def fetcher(uri: str) -> bytes:
        fetched.append(uri)
        return b"\x89PNG-fake"

    adapter, bundle = _adapter(app, image_fetcher=fetcher)
    try:
        report, tokens = await adapter.run_visual_qa(
            "job-907", [{"slide_id": "s1", "image_uri": "/v1/decks/d1/render/s1"}]
        )
    finally:
        await bundle["client"].aclose()
    assert tokens == 7
    assert fetched == ["/v1/decks/d1/render/s1"]
    assert report["slide_assessments"] == [{"slide_id": "s1", "issues": ["crop"]}]


def test_office_headers_carry_identity_chain():
    headers = _headers("t-1", "tenant-x", "job-y")
    assert headers["x-trace-id"] == "t-1"
    assert headers["X-Tenant-Id"] == "tenant-x"
    assert headers["X-Job-Id"] == "job-y"


@pytest.mark.asyncio
async def test_office_adapter_sends_tenant_and_job():
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    seen = {}

    async def schema(request: Request) -> JSONResponse:
        seen["headers"] = dict(request.headers)
        return JSONResponse({"layouts": []})

    app = Starlette(routes=[Route("/v1/decks/schema", schema, methods=["GET"])])
    adapter = OfficeHttpAdapter(base_url="http://office.test", trace_id="t-of", tenant_id="tenant-of", timeout=10.0)
    adapter._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://office.test")
    try:
        await adapter.get_deck_schema("site-job-1", "tech_dark")
    finally:
        await adapter.aclose()
    headers = {k.lower(): v for k, v in seen["headers"].items()}
    assert headers.get("x-tenant-id") == "tenant-of"
    assert headers.get("x-job-id") == "site-job-1"
    assert headers.get("x-trace-id") == "t-of"


def test_cancel_escalation_terminates_registered_process():
    from fusion_cowork.engine import proc_guard

    async def scenario():
        proc = await asyncio.create_subprocess_exec("sleep", "60", start_new_session=True)
        proc_guard.register("exec-907", "sleep-child", proc)
        outcomes = await proc_guard.terminate_all("exec-907", grace_seconds=2.0)
        return proc, outcomes

    proc, outcomes = asyncio.run(scenario())
    assert outcomes.get("sleep-child") in ("terminated", "escalate_killed")
    assert proc.returncode is not None


def test_engine_cancel_triggers_escalation():
    from fusion_cowork.engine import proc_guard
    from fusion_cowork.engine.workflow import WorkflowEngine

    engine = WorkflowEngine.__new__(WorkflowEngine)
    engine._cancel_flags = {"exec-esc": False}
    engine._cancellable_node_tasks = {}
    engine._pause_events = {}
    engine._hitl_gate_cancel = lambda exec_id: None

    class _Proc:
        pid = None
        returncode = None

        def terminate(self):
            self.returncode = 0

    proc = _Proc()
    proc_guard.register("exec-esc", "child", proc)
    try:
        # unknown execution stays a no-op returning False
        assert engine.cancel("exec-other") is False
        assert engine.cancel("exec-esc") is True
        # idempotent repeated cancel is safe
        assert engine.cancel("exec-esc") is True
    finally:
        proc_guard.unregister("exec-esc", "child")
    assert engine._cancel_flags["exec-esc"] is True
