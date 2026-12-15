"""Node-level interrupt (LangGraph pattern) — a node parks the run via interrupt(); the injected resume value reaches the same await point after re-execution, durable through the directive channel."""

from __future__ import annotations

import asyncio
import time

import pytest

from fusion_cowork.engine.events import EventEmitter
from fusion_cowork.engine.interrupt import interrupt
from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.engine.run_persistence import RunStateStore
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine
from fusion_cowork.nodes import import_all_nodes
from fusion_cowork.server.web_api import RunRegistry

TWO_PHASE = "interrupt_two_phase"
TWO_STAGE = "interrupt_two_stage"


@pytest.fixture(autouse=True)
def _ensure_nodes_registered():
    # full-suite ordering: an earlier test may NodeRegistry.clear() — re-register defensively
    # (import_all_nodes() is called lazily only when verify_objective is absent, to avoid
    # clobbering another test module's freshly-registered names)
    if NodeRegistry.create("verify_objective") is None:
        import_all_nodes()
    for cls in (_TwoPhaseNode, _TwoStageNode):
        NodeRegistry.register(cls, force=True)


@register_node
class _TwoPhaseNode(BaseNode):
    name = TWO_PHASE
    display_name = "Interrupt Two Phase"
    category = NodeCategory.TOOL
    description = "test: draft -> human edit -> finalize"
    icon = "P"
    default_label = "TwoPhase"

    calls = 0

    async def execute(self, inputs: dict) -> NodeResult:
        type(self).calls += 1
        edited = interrupt("final_text", payload={"draft": "d1"})
        return NodeResult(status=NodeStatus.SUCCESS, data={"final": edited, "calls": type(self).calls}, summary="ok")


@register_node
class _TwoStageNode(BaseNode):
    name = TWO_STAGE
    display_name = "Interrupt Two Stage"
    category = NodeCategory.TOOL
    description = "test: two sequential interrupts in one node"
    icon = "S"
    default_label = "TwoStage"

    calls = 0

    async def execute(self, inputs: dict) -> NodeResult:
        type(self).calls += 1
        v1 = interrupt("k1")
        v2 = interrupt("k2")
        return NodeResult(status=NodeStatus.SUCCESS, data={"v1": v1, "v2": v2}, summary="ok")


def _wf(node_name: str) -> Workflow:
    wf = Workflow(name=f"interrupt-wf-{node_name}")
    node = NodeRegistry.create(node_name)
    wf.add_node(node)
    return wf


async def _wait_parked(engine: WorkflowEngine, exec_id: str, timeout: float = 5.0):
    for _ in range(int(timeout * 50)):
        park = engine.interrupt_pending(exec_id)
        if park is not None:
            return park
        await asyncio.sleep(0.02)
    return None


async def _wait_settled(engine: WorkflowEngine, exec_id: str, timeout: float = 5.0):
    # park + cleared pause event + BLOCKED step recorded — wave processing complete
    from fusion_cowork.engine.node import NodeStatus

    for _ in range(int(timeout * 50)):
        execution = engine._executions.get(exec_id)
        blocked = execution is not None and any(s.status == NodeStatus.BLOCKED for s in execution.steps)
        if engine.interrupt_pending(exec_id) and engine.is_paused(exec_id) and blocked:
            return True
        await asyncio.sleep(0.02)
    return False


class TestNodeInterrupt:
    async def test_park_then_resume_same_await_point(self):
        _TwoPhaseNode.calls = 0
        eng = WorkflowEngine()
        exec_id = "run-interrupt-park-resume"
        task = asyncio.create_task(eng.execute(_wf(TWO_PHASE), execution_id=exec_id))
        park = await _wait_parked(eng, exec_id)
        assert park is not None
        assert park["key"] == "final_text"
        assert park["payload"] == {"draft": "d1"}
        assert _TwoPhaseNode.calls == 1
        assert await _wait_settled(eng, exec_id)
        assert eng.resolve_interrupt(exec_id, "final_text", "edited-v2")
        execution = await task
        assert execution.status.value == "success"
        assert _TwoPhaseNode.calls == 2
        final_step = [s for s in execution.steps if s.status == NodeStatus.SUCCESS][-1]
        assert final_step.output_data["final"] == "edited-v2"
        assert eng.interrupt_pending(exec_id) is None

    async def test_resume_via_directive(self):
        _TwoPhaseNode.calls = 0
        eng = WorkflowEngine()
        exec_id = "run-interrupt-directive"
        task = asyncio.create_task(eng.execute(_wf(TWO_PHASE), execution_id=exec_id))
        assert await _wait_parked(eng, exec_id) is not None
        assert await _wait_settled(eng, exec_id)
        assert eng.add_directive(exec_id, {"action": "interrupt_resume", "key": "final_text", "value": "via-directive"})
        execution = await task
        assert execution.status.value == "success"
        final_step = [s for s in execution.steps if s.status == NodeStatus.SUCCESS][-1]
        assert final_step.output_data["final"] == "via-directive"

    async def test_preseeded_value_never_parks(self):
        _TwoPhaseNode.calls = 0
        eng = WorkflowEngine()
        exec_id = "run-interrupt-preseed"
        eng.resolve_interrupt(exec_id, "final_text", "pre-seeded")
        execution = await eng.execute(_wf(TWO_PHASE), execution_id=exec_id)
        assert execution.status.value == "success"
        assert _TwoPhaseNode.calls == 1
        assert eng.interrupt_pending(exec_id) is None

    async def test_two_sequential_interrupts(self):
        _TwoStageNode.calls = 0
        eng = WorkflowEngine()
        exec_id = "run-interrupt-two-stage"
        task = asyncio.create_task(eng.execute(_wf(TWO_STAGE), execution_id=exec_id))
        park = await _wait_parked(eng, exec_id)
        assert park is not None and park["key"] == "k1"
        assert await _wait_settled(eng, exec_id)
        eng.resolve_interrupt(exec_id, "k1", "first")
        park = await _wait_parked(eng, exec_id)
        assert park is not None and park["key"] == "k2"
        assert await _wait_settled(eng, exec_id)
        assert _TwoStageNode.calls == 2
        eng.resolve_interrupt(exec_id, "k2", "second")
        execution = await task
        assert execution.status.value == "success"
        final_step = [s for s in execution.steps if s.status == NodeStatus.SUCCESS][-1]
        assert final_step.output_data == {"v1": "first", "v2": "second"}
        assert _TwoStageNode.calls == 3

    async def test_interrupt_outside_execution_raises(self):
        with pytest.raises(RuntimeError, match="outside engine node execution"):
            interrupt("k")

    def test_lazy_export(self):
        import fusion_cowork

        assert callable(fusion_cowork.interrupt)
        assert fusion_cowork.InterruptError is not None


class TestInterruptDurability:
    def _wf_def(self) -> dict:
        return {
            "name": "interrupt-wf-durable",
            # terminal verify_objective keeps the registry's delivery gate satisfied even
            # when the recovered snapshot already contains a BLOCKED marker for the parked node
            "nodes": [
                {"id": "n1", "name": TWO_PHASE, "config": {}},
                {
                    "id": "n2",
                    "name": "verify_objective",
                    "config": {
                        "params": {
                            "objective": "final_text resolved",
                            "deliverable": "durable-edit",
                            "rubric": ["durable-edit"],
                        }
                    },
                },
            ],
            "edges": [{"source_id": "n1", "target_id": "n2"}],
        }

    async def test_resume_value_persisted_and_replayed_on_recovery(self, tmp_path):
        _TwoPhaseNode.calls = 0
        db = tmp_path / "run_states.db"
        emitter = EventEmitter()
        engine1 = WorkflowEngine(event_emitter=emitter)
        reg1 = RunRegistry(engine1, event_emitter=emitter, run_store=RunStateStore(db))
        started = reg1.start(self._wf_def(), workflow_id="wf_int", workflow_name="interrupt-wf-durable")
        run_id = started["run_id"]
        for _ in range(250):
            if engine1.interrupt_pending(run_id):
                break
            await asyncio.sleep(0.02)
        assert engine1.interrupt_pending(run_id) is not None
        assert await _wait_settled(engine1, run_id)
        # the resume value travels through the directive channel: persist it the same way
        # web_api.RunRegistry.directive() does, but kill -9 BEFORE the live run consumes it
        # (reg1.directive would also wake the parked run — not the crash scenario here)
        directive_row = {
            "action": "interrupt_resume",
            "at": time.time(),
            "payload": {"action": "interrupt_resume", "key": "final_text", "value": "durable-edit"},
        }
        record = reg1._runs[run_id]
        record.setdefault("directives", []).append(directive_row)
        # mirror the BLOCKED step into the record (the async _on_event mirror may not have
        # run yet — in a real kill-9 the last event batch is whatever was persisted then)
        record["steps"] = [RunRegistry._step_dict(s) for s in engine1._executions[run_id].steps]
        reg1._persist(run_id)
        # kill -9: drop the parked run without resolving
        reg1._tasks[run_id].cancel()
        _TwoPhaseNode.calls = 0
        # fresh engine + registry over the same store; recovery replays the persisted directive
        emitter2 = EventEmitter()
        engine2 = WorkflowEngine(event_emitter=emitter2)
        reg2 = RunRegistry(engine2, event_emitter=emitter2, run_store=RunStateStore(db))
        await reg2.recover_persisted()
        assert engine2._interrupt_resumes.get(run_id, {}).get("final_text") == "durable-edit"
        # recovery may already have consumed the pre-seeded value before resume() — poll
        # terminal state first, then resume only if still paused
        rec = None
        for _ in range(250):
            rec = reg2.get(run_id)
            if rec and rec.get("status") not in ("running", "paused"):
                break
            await asyncio.sleep(0.02)
        if rec["status"] == "paused":
            assert reg2.resume(run_id)
            for _ in range(250):
                rec = reg2.get(run_id)
                if rec and rec.get("status") not in ("running", "paused"):
                    break
                await asyncio.sleep(0.02)
        assert rec["status"] == "success"
        assert _TwoPhaseNode.calls == 1


class TestInterruptDeadline:
    # issue #805: bounded park — an unanswered interrupt fails the run visibly after the deadline

    async def test_unanswered_interrupt_fails_after_deadline(self):
        _TwoPhaseNode.calls = 0
        eng = WorkflowEngine(interrupt_timeout_s=0.3)
        exec_id = "run-interrupt-deadline"
        task = asyncio.create_task(eng.execute(_wf(TWO_PHASE), execution_id=exec_id))
        assert await _wait_settled(eng, exec_id)
        execution = await asyncio.wait_for(task, timeout=10.0)
        assert execution.status.value == "failed"
        assert "interrupt timed out" in (execution.error or "")
        assert "final_text" in (execution.error or "")
        assert _TwoPhaseNode.calls == 1
        assert eng.interrupt_pending(exec_id) is None

    async def test_resolve_before_deadline_cancels_timer(self):
        _TwoPhaseNode.calls = 0
        eng = WorkflowEngine(interrupt_timeout_s=0.5)
        exec_id = "run-interrupt-deadline-resolved"
        task = asyncio.create_task(eng.execute(_wf(TWO_PHASE), execution_id=exec_id))
        assert await _wait_settled(eng, exec_id)
        assert eng.resolve_interrupt(exec_id, "final_text", "in-time")
        execution = await asyncio.wait_for(task, timeout=10.0)
        assert execution.status.value == "success"
        final_step = [s for s in execution.steps if s.status == NodeStatus.SUCCESS][-1]
        assert final_step.output_data["final"] == "in-time"
        assert _TwoPhaseNode.calls == 2
        assert exec_id not in eng._interrupt_timers

    async def test_two_stage_rearms_per_park(self):
        _TwoStageNode.calls = 0
        eng = WorkflowEngine(interrupt_timeout_s=0.4)
        exec_id = "run-interrupt-deadline-two-stage"
        task = asyncio.create_task(eng.execute(_wf(TWO_STAGE), execution_id=exec_id))
        assert await _wait_settled(eng, exec_id)
        eng.resolve_interrupt(exec_id, "k1", "first")
        assert await _wait_settled(eng, exec_id)
        # second park unanswered: the re-armed timer fires and fails the run
        execution = await asyncio.wait_for(task, timeout=10.0)
        assert execution.status.value == "failed"
        assert "k2" in (execution.error or "")

    def test_default_unbounded(self, monkeypatch):
        monkeypatch.delenv("FUSION_COWORK_INTERRUPT_TIMEOUT", raising=False)
        eng = WorkflowEngine()
        assert eng._interrupt_timeout_s == 0.0
        eng._arm_interrupt_timer("x", "n", "k")
        assert "x" not in eng._interrupt_timers
