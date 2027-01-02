"""issue #988: runs parked at a HITL gate resume automatically after a restart
when the pending approval journal survived — headless dispatch scenarios have
no operator to press resume, so startup recovery used to strand them forever
in paused state while the dispatch job kept waiting.

- paused_reason="hitl" + live pending journal entry -> auto-resume on recovery
- crash-paused / manual-paused runs keep the manual-resume semantics (#191)
- pending entry lost (consumed pre-crash) -> stays paused, nothing to wait on
- FUSION_COWORK_RECOVERY_HITL_RESUME=0 opts out
"""

import asyncio
import json
import logging

import pytest

from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.server.web_api import RunRegistry as RunsAPI


class MockOk988(BaseNode):
    name = "mock_ok_988"
    display_name = "Mock OK 988"
    category = "tool"
    description = "mock"
    icon = "x"
    default_label = "mock"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"ok": True}, summary="ok")


@pytest.fixture()
def _mock_node():
    register_node(MockOk988)
    yield
    NodeRegistry.unregister("mock_ok_988", force=True)


def _wf_def():
    return {"name": "t988", "nodes": [{"id": "gate", "name": "mock_ok_988", "params": {}}], "edges": []}


class _FakeExecution:
    def __init__(self):
        self.steps = []
        self.status = NodeStatus.SUCCESS
        self.result_summary = ""
        self.error = None


class _FakeJournal:
    def __init__(self, pending):
        self._pending = pending

    def pending_for_run(self, run_id):
        return self._pending


class _FakePM:
    def __init__(self):
        self.restored = 0

    def restore_pending_details(self, entries):
        self.restored = len(entries)
        return self.restored


class _FakeEngine:
    _node_heartbeat_s = 30.0

    def __init__(self, journal=None, resume_result=True):
        self._approval_journal = journal
        self._permission_manager = _FakePM()
        self._pause_events = {"run_988": asyncio.Event()}
        self._resume_result = resume_result
        self.resumed = []
        self.executed = []

    def resume(self, run_id):
        self.resumed.append(run_id)
        return self._resume_result

    def hitl_pending(self, run_id):
        return False

    def add_directive(self, run_id, payload):
        return False

    async def execute(self, wf, initial_input=None, execution_id="", **kwargs):
        self.executed.append({"wf": wf, "kwargs": kwargs})
        return _FakeExecution()


def _row(status="paused", paused_reason="hitl"):
    return {
        "run_id": "run_988",
        "workflow_def": json.dumps(_wf_def()),
        "steps": '[{"node_id": "gate", "node_name": "mock_ok_988", "status": "blocked"}]',
        "directives": "[]",
        "status": status,
        "workflow_id": "wf988",
        "workflow_name": "t988",
        "created_at": 1.0,
        "memory": 1,
        "space_id": "",
        "paused_reason": paused_reason,
    }


class _Store:
    def __init__(self, rows):
        self._rows = rows

    def load_active(self):
        return self._rows

    def save(self, record, paused_reason=""):
        pass

    def delete(self, run_id):
        pass


def _api(engine, rows):
    api = RunsAPI(engine)
    api.run_store = _Store(rows)
    return api


@pytest.mark.usefixtures("_mock_node")
class TestHitlRecoveryResume:
    async def test_hitl_wait_run_auto_resumes(self, caplog):
        engine = _FakeEngine(journal=_FakeJournal(pending=[{"action_id": "a1"}]))
        api = _api(engine, [_row()])
        with caplog.at_level(logging.WARNING):
            n = await api.recover_persisted()
        assert n == 1
        assert engine.resumed == ["run_988"]
        assert api._runs["run_988"]["status"] == "running"
        assert "auto-resumed" in caplog.text

    async def test_crash_paused_run_stays_paused(self):
        engine = _FakeEngine(journal=_FakeJournal(pending=[]))
        api = _api(engine, [_row(status="running", paused_reason="")])
        n = await api.recover_persisted()
        assert n == 1
        assert engine.resumed == []
        assert api._runs["run_988"]["status"] == "paused"
        assert api._runs["run_988"]["paused_reason"] == "crash"

    async def test_manual_pause_stays_paused(self):
        engine = _FakeEngine(journal=_FakeJournal(pending=[{"action_id": "a1"}]))
        api = _api(engine, [_row(paused_reason="manual")])
        await api.recover_persisted()
        assert engine.resumed == []
        assert api._runs["run_988"]["status"] == "paused"

    async def test_hitl_wait_without_pending_journal_stays_paused(self):
        engine = _FakeEngine(journal=_FakeJournal(pending=[]))
        api = _api(engine, [_row()])
        await api.recover_persisted()
        assert engine.resumed == []
        assert api._runs["run_988"]["status"] == "paused"

    async def test_auto_resume_opt_out_env(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_RECOVERY_HITL_RESUME", "0")
        engine = _FakeEngine(journal=_FakeJournal(pending=[{"action_id": "a1"}]))
        api = _api(engine, [_row()])
        await api.recover_persisted()
        assert engine.resumed == []
        assert api._runs["run_988"]["status"] == "paused"

    async def test_dead_pause_event_relaunch_revives_run(self, caplog):
        # engine resume returns False (no pause event) -> #372 relaunch path
        # restarts execution from the snapshot; the run is still revived, which
        # is exactly what #988 wants — a stranded gate never comes back.
        engine = _FakeEngine(journal=_FakeJournal(pending=[{"action_id": "a1"}]), resume_result=False)
        api = _api(engine, [_row()])
        with caplog.at_level(logging.WARNING):
            await api.recover_persisted()
        assert engine.resumed == ["run_988"]
        assert api._runs["run_988"]["status"] == "running"
        assert "auto-resumed" in caplog.text
