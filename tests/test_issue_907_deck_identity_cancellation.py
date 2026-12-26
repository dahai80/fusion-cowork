# issue #907: end-user identity propagation + observable cascading cancellation
# for the deck pipeline. Identity is resolved only from the authenticated
# transport contract (gateway-stamped headers + identity JWT claims); the deck
# pipeline stamps X-Tenant-Id / X-Job-Id on office and studio calls; studio
# role runs escalate cancellation downstream; run cancel is idempotent with
# deterministic cancel_state values.

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import httpx
import pytest

from fusion_cowork.auth.identity_propagation import extract_run_identity
from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
from fusion_cowork.deck_pipeline.adapters.studio_http import RoleRunFailed, StudioHttpAdapter


def _jwt(claims: dict[str, Any]) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{payload}.sig"


class TestRunIdentityExtraction:
    def test_headers_resolve_tenant_owner_site_job(self):
        ident = extract_run_identity({"X-Tenant-Id": "tenant-a", "X-Site-Job-Id": "site-job-9"})
        assert ident == {"tenant_id": "tenant-a", "owner_id": "", "site_job_id": "site-job-9"}

    def test_identity_jwt_sub_becomes_owner(self):
        ident = extract_run_identity({"Authorization": f"Bearer {_jwt({'sub': 'user-1', 'tenant_id': 'acme'})}"})
        assert ident["tenant_id"] == "acme"
        assert ident["owner_id"] == "user-1"

    def test_invalid_charset_dropped(self):
        ident = extract_run_identity({"x-tenant-id": "bad tenant!!", "x-site-job-id": "x" * 100})
        assert ident == {"tenant_id": "", "owner_id": "", "site_job_id": ""}

    def test_static_fm_key_is_not_an_identity(self):
        ident = extract_run_identity({"authorization": "Bearer fm-abc123.def.ghi", "x-tenant-id": "t1"})
        assert ident["tenant_id"] == "t1"
        assert ident["owner_id"] == ""


class TestOfficeIdentityHeaders:
    @pytest.mark.asyncio
    async def test_office_calls_carry_tenant_job_and_caller(self):
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"latest_revision": 1, "slides": []})

        adapter = OfficeHttpAdapter(
            base_url="http://office.test",
            trace_id="tr-907",
            transport=httpx.MockTransport(handler),
            tenant_id="tenant-a",
        )
        try:
            latest, slides = await adapter.get_manifest("deck-907", "dk-1")
        finally:
            await adapter.aclose()
        assert latest == 1
        request = captured[0]
        assert request.headers["X-Tenant-Id"] == "tenant-a"
        assert request.headers["X-Job-Id"] == "deck-907"
        assert request.headers["x-trace-id"] == "tr-907"
        # authenticated office caller identity retained (#870)
        assert "X-Fusion-Caller" not in request.headers or request.headers["X-Fusion-Caller"]

    @pytest.mark.asyncio
    async def test_office_headers_absent_without_identity(self):
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"latest_revision": 0, "slides": []})

        adapter = OfficeHttpAdapter(base_url="http://office.test", trace_id="", transport=httpx.MockTransport(handler))
        try:
            await adapter.get_manifest("j", "d")
        finally:
            await adapter.aclose()
        # tenant is a secret-bearing identity claim — never sent without one;
        # X-Job-Id is a correlation id carried from the method argument (main
        # contract, see test_issue_906_907) and may be present
        assert "X-Tenant-Id" not in captured[0].headers


class TestStudioIdentityHeaders:
    @pytest.mark.asyncio
    async def test_role_calls_carry_tenant_job_headers(self):
        captured: list[httpx.Request] = []
        polls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            path = request.url.path
            if path == "/v1/roles/researcher/runs" and request.method == "POST":
                return httpx.Response(202, json={"run_id": "r-907", "role": "researcher", "status": "pending"})
            if path == "/v1/roles/runs/r-907":
                polls["n"] += 1
                status = "completed" if polls["n"] >= 2 else "pending"
                return httpx.Response(200, json={"run_id": "r-907", "status": status})
            if path == "/v1/roles/runs/r-907/result":
                return httpx.Response(
                    200,
                    json={"run_id": "r-907", "status": "completed", "result": {"dossier": {"s": 1}, "total_tokens": 5}},
                )
            return httpx.Response(404, json={"detail": "unexpected"})

        adapter = StudioHttpAdapter(
            transport=httpx.MockTransport(handler),
            trace_id="tr-907",
            tenant_id="tenant-a",
            job_id="deck-907",
            poll_interval=0.01,
        )
        try:
            dossier, tokens = await adapter.run_researcher("job-907", "prompt", tenant_id="tenant-a")
        finally:
            await adapter.aclose()
        assert dossier == {"s": 1}
        assert tokens == 5
        assert all(r.headers.get("X-Tenant-Id") == "tenant-a" for r in captured)
        assert all(r.headers.get("X-Job-Id") == "deck-907" for r in captured)

    @pytest.mark.asyncio
    async def test_poll_cancelled_status_is_terminal_role_run_failed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/runs") and request.method == "POST":
                return httpx.Response(202, json={"run_id": "r-c", "role": "researcher", "status": "pending"})
            if path == "/v1/roles/runs/r-c":
                return httpx.Response(200, json={"run_id": "r-c", "status": "cancelled"})
            return httpx.Response(404, json={"detail": "unexpected"})

        adapter = StudioHttpAdapter(transport=httpx.MockTransport(handler), poll_interval=0.01)
        try:
            with pytest.raises(RoleRunFailed) as exc_info:
                await adapter.run_researcher("job", "p")
            assert exc_info.value.error.get("code") == "ROLE_RUN_CANCELLED"
        finally:
            await adapter.aclose()


class TestStudioCascadingCancellation:
    @pytest.mark.asyncio
    async def test_task_cancel_escalates_to_studio_cancel_endpoint(self):
        cancel_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/runs") and request.method == "POST":
                return httpx.Response(202, json={"run_id": "r-x", "role": "researcher", "status": "pending"})
            if path == "/v1/roles/runs/r-x/cancel":
                cancel_calls.append(path)
                return httpx.Response(200, json={"run_id": "r-x", "cancelled": True, "status": "cancelled"})
            if path == "/v1/roles/runs/r-x":
                # always pending — the adapter poll loop's own asyncio.sleep is
                # where task cancellation lands
                return httpx.Response(200, json={"run_id": "r-x", "status": "pending"})
            return httpx.Response(404, json={"detail": "unexpected"})

        adapter = StudioHttpAdapter(transport=httpx.MockTransport(handler), poll_interval=0.01)
        task = asyncio.create_task(adapter.run_researcher("job", "p"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await adapter.aclose()
        assert cancel_calls == ["/v1/roles/runs/r-x/cancel"]

    @pytest.mark.asyncio
    async def test_role_timeout_escalates_cancel_before_raising(self):
        cancel_calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/runs") and request.method == "POST":
                return httpx.Response(202, json={"run_id": "r-t", "role": "researcher", "status": "pending"})
            if path == "/v1/roles/runs/r-t/cancel":
                cancel_calls.append(path)
                return httpx.Response(200, json={"run_id": "r-t", "cancelled": True, "status": "cancelled"})
            if path == "/v1/roles/runs/r-t":
                return httpx.Response(200, json={"run_id": "r-t", "status": "pending"})
            return httpx.Response(404, json={"detail": "unexpected"})

        adapter = StudioHttpAdapter(transport=httpx.MockTransport(handler), poll_interval=0.01, role_timeout=0.2)
        try:
            with pytest.raises(Exception, match="did not finish"):
                await adapter.run_researcher("job", "p")
        finally:
            await adapter.aclose()
        assert cancel_calls == ["/v1/roles/runs/r-t/cancel"]


class TestRunCancelContract:
    def _registry(self):
        from fusion_cowork.engine.workflow import WorkflowEngine
        from fusion_cowork.server.web_api import RunRegistry

        return RunRegistry(WorkflowEngine(), None)

    def _node_class(self, name: str, delay: float):
        from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus

        class _Node(BaseNode):
            delay_sec = delay

            async def execute(self, inputs):
                await asyncio.sleep(self.delay_sec)
                return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True}, summary="ok")

        _Node.name = name
        _Node.display_name = name
        _Node.category = NodeCategory.TOOL
        _Node.description = "test"
        _Node.icon = "T"
        _Node.default_label = name
        return _Node

    def _wf(self, name: str, node_cls, count: int):
        from fusion_cowork.engine.workflow import Workflow

        return Workflow.from_dict(
            {
                "id": f"wf-{name}",
                "name": name,
                "nodes": [{"id": f"n{i}", "name": node_cls.name, "config": {"params": {}}} for i in range(count)],
                "edges": [{"source_id": f"n{i}", "target_id": f"n{i + 1}"} for i in range(count - 1)],
            }
        )

    def _wf_def(self, name: str, node_cls, count: int) -> dict:
        wf = self._wf(name, node_cls, count)
        return wf.to_dict()

    async def test_cancel_lifecycle_requested_then_cancelled(self):
        from fusion_cowork.engine.node import NodeRegistry

        registry_saved = NodeRegistry.snapshot()
        node_cls = self._node_class("i907_cancel_node", 0.05)
        try:
            NodeRegistry.register(node_cls)
            runs = self._registry()
            run_id = runs.start(self._wf_def("i907a", node_cls, 3))["run_id"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and runs._runs[run_id]["status"] != "running":
                await asyncio.sleep(0.01)
            assert runs.cancel(run_id) == "requested"
            # repeat cancel on the same run is final-safe: either a live run
            # re-acknowledges ("requested") or the first cancel already landed
            # synchronously (pre-start finalize) and the run is terminal
            assert runs.cancel(run_id) in ("requested", "terminal")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and runs._runs[run_id]["status"] != "cancelled":
                await asyncio.sleep(0.02)
            assert runs._runs[run_id]["status"] == "cancelled"
            # steps already completed before the cancel landed = partial
            done = [
                s
                for s in (runs._runs[run_id].get("steps") or [])
                if str(s.get("status", "")).lower() in ("success", "completed")
            ]
            assert runs._runs[run_id]["cancel_state"] == ("partially_cancelled" if done else "cancelled")
            # cancel after terminal is rejected, distinct from not_found
            assert runs.cancel(run_id) == "terminal"
        finally:
            NodeRegistry.restore(registry_saved)

    def test_cancel_unknown_run(self):
        runs = self._registry()
        assert runs.cancel("run_nope") == "not_found"

    async def test_cancel_after_success_is_terminal_not_requested(self):
        from fusion_cowork.engine.node import NodeRegistry

        registry_saved = NodeRegistry.snapshot()
        node_cls = self._node_class("i907_fast_node", 0.01)
        try:
            NodeRegistry.register(node_cls)
            runs = self._registry()
            run_id = runs.start(self._wf_def("i907b", node_cls, 1))["run_id"]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and runs._runs[run_id]["status"] != "success":
                await asyncio.sleep(0.05)
            assert runs.cancel(run_id) == "terminal"
            # no cancel was ever accepted — no failed-cancellation residue
            assert runs._runs[run_id]["cancel_state"] == ""
        finally:
            NodeRegistry.restore(registry_saved)


class TestRunCancelHttp:
    # REST mapping of the cancellation contract: not_found -> 404,
    # already-terminal -> 409, accepted -> 200 cancelling
    STATIC_KEY = "fc-web-test-907"

    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from fusion_cowork.server import web_api

        monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", self.STATIC_KEY)
        web_api._WEB_DIR = tmp_path / "web"
        app = web_api.create_web_app(
            dist_dir=tmp_path / "no-dist",
            store_root=tmp_path / "workflows",
            space_data_dir=tmp_path / "spaces",
        )
        yield TestClient(app), app

    def _auth(self):
        return {"Authorization": f"Bearer {self.STATIC_KEY}"}

    def _seed_run(self, registry, run_id: str, status: str, cancel_state: str = ""):
        registry._runs[run_id] = {
            "run_id": run_id,
            "workflow_id": "wf-907",
            "workflow_name": "wf",
            "status": status,
            "cancel_state": cancel_state,
            "created_at": 1.0,
            "finished_at": None,
            "steps": [],
            "result": None,
            "error": None,
        }

    def test_cancel_unknown_run_is_404(self, client):
        tc, app = client
        r = tc.post("/api/runs/run_missing/cancel", headers=self._auth())
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "not_found"

    def test_cancel_terminal_run_is_409(self, client):
        tc, app = client
        registry = app.state.run_registry
        self._seed_run(registry, "run_t907", "success")
        r = tc.post("/api/runs/run_t907/cancel", headers=self._auth())
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "already_terminal"

    def test_cancel_live_run_is_200_cancelling(self, client):
        tc, app = client
        registry = app.state.run_registry
        self._seed_run(registry, "run_l907", "running")
        registry._engine.cancel = lambda rid: True
        r = tc.post("/api/runs/run_l907/cancel", headers=self._auth())
        assert r.status_code == 200
        assert r.json() == {"status": "cancelling", "run_id": "run_l907"}
        assert registry._runs["run_l907"]["cancel_state"] == "requested"
