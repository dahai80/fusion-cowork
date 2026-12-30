"""G1 approval records live in the factory-ai approval store (operator
architecture 2026-12-28): the console Business card decides against
factory-ai approval.decide (CAS rowid), so the cowork gate pause must
consume the factory-ai decision. When the parked factory_gate carries a
factory binding (factory_api_url + project_id), the engine parks exactly
once, registers one approval.request row (action quote-approve, bound to
the project), and the wait loop polls approval.list until the factory-ai
row flips — approved wakes the run, rejected fails it visibly. Without a
binding (or with the daemon unreachable) the local HITL flow is the only
decision surface, unchanged."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

import pytest

from fusion_cowork.engine import PermissionLevel, PermissionManager
from fusion_cowork.engine.node import NodeStatus
from fusion_cowork.engine.workflow import WorkflowEngine, WorkflowStatus
from fusion_cowork.templates.template_manager import TemplateManager

STAGES = ("scout", "admit", "bid", "build", "deliver", "accept")
PROJECT_REF = "proj-fixture-1"
PROJECT_ID = "ai-4242"


def _make_fixtures(tmp_path, stages=STAGES):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir(exist_ok=True)
    for stage in stages:
        (fixtures / f"{stage}.json").write_text(
            json.dumps({"ref": PROJECT_REF, "stage": stage, "ok": True}), encoding="utf-8"
        )
    return fixtures


def _pm(monkeypatch):
    monkeypatch.delenv("FUSION_GUARD_ENABLED", raising=False)
    monkeypatch.delenv("FUSION_COWORK_HITL_PAUSE", raising=False)
    monkeypatch.delenv("FUSION_COWORK_HITL_TIMEOUT", raising=False)
    monkeypatch.delenv("FUSION_FACTORY_API_URL", raising=False)
    monkeypatch.delenv("FUSION_EVIDENCE_URL", raising=False)
    return PermissionManager(level=PermissionLevel.CONFIRM)


def _workflow_from_template(param_values=None):
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    mgr = TemplateManager()
    wf = mgr.template_to_workflow("factory_main_loop", param_values=param_values)
    assert wf is not None
    return wf


def _read_evidence(fixtures):
    path = fixtures / "evidence.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class _FactoryApprovalFake:
    # minimal factory-ai control plane: JSON-RPC 2.0 over TCP HTTP (the real
    # daemon serves the same surface on 127.0.0.1:11519)
    def __init__(self):
        self.requests = []
        self.status = "pending"
        self.server = None
        self.port = 0

    async def start(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _serve(self, reader, writer):
        try:
            content_length = 0
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if line in (b"\r\n", b"\n", b""):
                    break
                if line.lower().startswith(b"content-length:"):
                    content_length = int(line.split(b":", 1)[1].strip())
            body = json.loads(await reader.readexactly(content_length) if content_length else b"{}")
            result = self._handle(body)
            resp = {"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        except Exception as exc:  # pragma: no cover - transport guard
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": str(exc)}}
        payload = json.dumps(resp).encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        await writer.drain()
        writer.close()

    def _handle(self, body):
        method = body.get("method")
        params = body.get("params") or {}
        if method == "approval.request":
            self.requests.append(params)
            return {"id": 41}
        if method == "approval.list":
            return {
                "approvals": [
                    {
                        "id": 41,
                        "ref": "apr-fake",
                        "subject_type": "g1_quote",
                        "subject_hash": "fake",
                        "action": "quote-approve",
                        "status": self.status,
                        "requested_at": "2026-12-28T00:00:00Z",
                    }
                ],
                "count": 1,
            }
        if method == "approval.decide":
            self.decide_calls.append(params)
            self.status = params.get("decision", self.status)
            return {"id": params.get("id"), "decision": params.get("decision")}
        raise AssertionError(f"unexpected method {method}")

    decide_calls = []

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


async def _wait_request(fake, timeout=5.0):
    for _ in range(int(timeout * 50)):
        if fake.requests:
            return fake.requests[0]
        await asyncio.sleep(0.02)
    return None


class TestFactoryGateApprovalBridge:
    @pytest.mark.asyncio
    async def test_gate_park_requests_factory_approval_and_consumes_decision(self, tmp_path, monkeypatch):
        pytest.importorskip("httpx")
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        fake = _FactoryApprovalFake()
        await fake.start()
        try:
            eng = WorkflowEngine(permission_manager=pm)
            wf = _workflow_from_template(
                {
                    "fixtures_dir": str(fixtures),
                    "project_ref": PROJECT_REF,
                    "project_id": PROJECT_ID,
                    "factory_api_url": fake.url,
                }
            )
            exec_id = f"run-factory-ok-{uuid.uuid4().hex[:8]}"
            task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
            request = await _wait_request(fake)
            assert request, "engine never registered the approval.request row"
            assert request["action"] == "quote-approve"
            assert request["project_id"] == PROJECT_ID
            assert request["subject_hash"]
            fake.status = "approved"
            # the G1 gate woke via the factory-ai row; factory_bid still parks
            # for its own explicit human approval (per-bid rule, unchanged)
            bid_action = None
            for _ in range(250):
                if eng.hitl_pending(exec_id):
                    for entry in pm.list_pending():
                        if entry.get("tool_name") == "factory_bid":
                            bid_action = entry["action_id"]
                            break
                if bid_action:
                    break
                await asyncio.sleep(0.02)
            assert bid_action, "bid stage never parked for its own approval"
            assert await pm.confirm_guard(bid_action, approved=True, approved_by="reviewer")
            assert eng.resolve_hitl(exec_id, True)
            execution = await asyncio.wait_for(task, timeout=10)
            assert execution.status == WorkflowStatus.SUCCESS
            gate_events = [e for e in _read_evidence(fixtures) if e["kind"] == "factory.gate"]
            assert gate_events, "gate body never recorded evidence"
            stages_done = [e["facts"]["stage"] for e in _read_evidence(fixtures) if e["kind"] == "factory.stage"]
            assert stages_done == list(STAGES)
        finally:
            await fake.stop()

    @pytest.mark.asyncio
    async def test_gate_factory_rejection_fails_visible(self, tmp_path, monkeypatch):
        pytest.importorskip("httpx")
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        fake = _FactoryApprovalFake()
        await fake.start()
        try:
            eng = WorkflowEngine(permission_manager=pm)
            wf = _workflow_from_template(
                {
                    "fixtures_dir": str(fixtures),
                    "project_ref": PROJECT_REF,
                    "project_id": PROJECT_ID,
                    "factory_api_url": fake.url,
                }
            )
            exec_id = f"run-factory-deny-{uuid.uuid4().hex[:8]}"
            task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
            await _wait_request(fake)
            fake.status = "rejected"
            execution = await asyncio.wait_for(task, timeout=10)
            assert execution.status == WorkflowStatus.FAILED
            assert any(s.status == NodeStatus.DENIED for s in execution.steps)
            stages_done = [e["facts"].get("stage") for e in _read_evidence(fixtures) if e["kind"] == "factory.stage"]
            assert "bid" not in stages_done
        finally:
            await fake.stop()

    @pytest.mark.asyncio
    async def test_factory_unreachable_keeps_local_hitl_deciding(self, tmp_path, monkeypatch):
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template(
            {
                "fixtures_dir": str(fixtures),
                "project_ref": PROJECT_REF,
                "project_id": PROJECT_ID,
                "factory_api_url": "http://127.0.0.1:9",  # nothing listens here
            }
        )
        exec_id = f"run-factory-offline-{uuid.uuid4().hex[:8]}"
        task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
        action_id = None
        for _ in range(250):
            if eng.hitl_pending(exec_id):
                for entry in pm.list_pending():
                    if entry.get("tool_name") == "factory_gate":
                        action_id = entry["action_id"]
                        break
            if action_id:
                break
            await asyncio.sleep(0.02)
        assert action_id, "unreachable factory-ai must leave the local HITL card deciding"
        assert await pm.confirm_guard(action_id, approved=True, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, True)
        # factory_bid still parks for its own explicit approval — approve and finish
        bid_action = None
        for _ in range(250):
            if eng.hitl_pending(exec_id):
                for entry in pm.list_pending():
                    if entry.get("tool_name") == "factory_bid":
                        bid_action = entry["action_id"]
                        break
            if bid_action:
                break
            await asyncio.sleep(0.02)
        assert bid_action, "bid stage never parked for its own approval"
        assert await pm.confirm_guard(bid_action, approved=True, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, True)
        execution = await asyncio.wait_for(task, timeout=10)
        assert execution.status == WorkflowStatus.SUCCESS


class TestGateFactoryBindingTemplate:
    def test_gate_params_carry_factory_binding(self):
        from fusion_cowork.nodes import import_all_nodes

        import_all_nodes()
        mgr = TemplateManager()
        wf = mgr.template_to_workflow(
            "factory_main_loop",
            param_values={
                "project_ref": PROJECT_REF,
                "project_id": PROJECT_ID,
                "factory_api_url": "http://127.0.0.1:11519",
            },
        )
        gate = next(n for n in wf.nodes.values() if n.name == "factory_gate")
        assert gate.config.params["factory_api_url"] == "http://127.0.0.1:11519"
        assert gate.config.params["project_id"] == PROJECT_ID

    def test_subject_hash_binds_run_and_node(self):
        from fusion_cowork.engine.factory_gate_bridge import gate_subject_hash

        h1 = gate_subject_hash("run-a", "gate_g1")
        h2 = gate_subject_hash("run-a", "gate_g1")
        h3 = gate_subject_hash("run-b", "gate_g1")
        assert h1 == h2 and h1 != h3
        assert h1 == hashlib.sha256(b"run-a:gate_g1").hexdigest()

    def test_binding_falls_back_to_cowork_env(self, monkeypatch):
        # 2026-12-30 empty-page incident: dispatchers that omit
        # factory_api_url (the scheduler trigger, the console per-lead
        # dispatch) left the parked gate with no binding, so no daemon
        # approval row was registered and the Business page card never
        # appeared. The bridge lives in cowork, which already carries
        # FUSION_FACTORY_API_URL — fall back to it before giving up.
        from fusion_cowork.engine.factory_gate_bridge import gate_factory_binding

        monkeypatch.setenv("FUSION_FACTORY_API_URL", "http://127.0.0.1:11519")
        binding = gate_factory_binding("run-env", "gate_g1", {"project_id": "ai-7"})
        assert binding is not None
        assert binding["factory_api_url"] == "http://127.0.0.1:11519"
        assert binding["project_id"] == "ai-7"
        monkeypatch.delenv("FUSION_FACTORY_API_URL", raising=False)
        assert gate_factory_binding("run-env", "gate_g1", {"project_id": "ai-7"}) is None
