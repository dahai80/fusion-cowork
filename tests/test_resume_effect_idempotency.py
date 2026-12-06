"""Resume effect idempotency: a mid-flight node crash must not duplicate committed effects.

Reproduces the recovery-bench Arm A finding (factory-research report
2026-12-05-recovery-postcondition-benchmark-plan.md): cowork resume skips completed
steps per NODE, not per side effect — a node interrupted between two external effects
re-executes the effects it already committed when the run resumes. Real recovery
path: RunStateStore.load_active -> Workflow.from_dict -> execute(resume_steps,
start_paused=True), mirroring web_api.recover_persisted.

World state (files + a SQLite effect ledger) is the oracle — never agent output.
"""

import json
import sqlite3
from pathlib import Path

import pytest

from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine

RUN_ID = "bench-run-1"


class CrashEffectNode(BaseNode):
    name = "crash_effect_node"
    display_name = "Crash effect node"
    category = "tool"
    description = "commits a file effect then crashes (or commits the remote effect)"
    icon = "x"
    default_label = "crash_effect"

    async def execute(self, inputs):
        params = self.config.params
        workspace = Path(params["workspace"])
        if self.effect_pending("artifact"):
            (workspace / "artifact.json").write_text(json.dumps({"v": 1}))
            _ledger_record(params["ledger"], "file", str(workspace / "artifact.json"))
            self.effect_committed("artifact")
        if params.get("crash"):
            raise RuntimeError("simulated hard crash between effects")
        if self.effect_pending("remote"):
            _ledger_record(params["ledger"], "http", "remote")
            self.effect_committed("remote")
        return NodeResult(status=NodeStatus.SUCCESS, data={"done": True}, summary="effects committed")


class FinalizeNode(BaseNode):
    name = "idem_finalize_node"
    display_name = "Finalize"
    category = "io"
    description = "terminal node"
    icon = "x"
    default_label = "finalize"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"finalized": True}, summary="finalized")


def _ledger_record(db_path, kind, target):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS effects (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, target TEXT, ts REAL)"
    )
    conn.execute("INSERT INTO effects (kind, target, ts) VALUES (?, ?, strftime('%s','now'))", (kind, target))
    conn.commit()
    conn.close()


def _ledger_count(db_path, kind):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS effects (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, target TEXT, ts REAL)"
    )
    row = conn.execute("SELECT COUNT(*) FROM effects WHERE kind = ?", (kind,)).fetchone()
    conn.close()
    return int(row[0])


@pytest.fixture()
def _crash_nodes():
    register_node(CrashEffectNode)
    register_node(FinalizeNode)
    yield
    NodeRegistry.unregister("crash_effect_node", force=True)
    NodeRegistry.unregister("idem_finalize_node", force=True)


def _build_wf(workspace: Path, ledger: str, crash: bool) -> Workflow:
    wf = Workflow(name="resume-idempotency")
    n1 = CrashEffectNode(node_id="effect_node")
    n1.config.params = {"workspace": str(workspace), "ledger": ledger, "crash": crash}
    n2 = FinalizeNode(node_id="finalize")
    wf.add_node(n1)
    wf.add_node(n2)
    wf.connect("effect_node", "finalize")
    return wf


async def _run_resume(engine: WorkflowEngine, wf: Workflow, steps: list) -> None:
    task = __import__("asyncio").create_task(
        engine.execute(wf, execution_id=RUN_ID, resume_steps=steps, start_paused=True)
    )
    for _ in range(500):
        if engine.is_paused(RUN_ID) or task.done():
            break
        await __import__("asyncio").sleep(0.02)
    if engine.is_paused(RUN_ID):
        engine.resume(RUN_ID)
    execution = await task
    assert execution.status.value in ("success", "completed"), f"resume did not complete: {execution.error}"


@pytest.mark.asyncio
async def test_resume_does_not_duplicate_committed_effects(tmp_path, _crash_nodes):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ledger = str(tmp_path / "effects.db")
    crash_flagged_wf = _build_wf(workspace, ledger, crash=True)
    # one journal across both phases — the journal is wired process-wide in production
    engine1 = WorkflowEngine(hitl_pause=False, effect_journal=_journal(tmp_path))
    execution = await engine1.execute(crash_flagged_wf, execution_id=RUN_ID)
    assert execution.status.value == "failed", "phase 1 must fail at the simulated crash"
    assert _ledger_count(ledger, "file") == 1, "file effect committed exactly once before crash"

    # side-channel snapshot at crash time: the mid-flight node is still "running"
    steps = [{"node_id": "effect_node", "node_name": "crash_effect_node", "status": "running"}]
    resumed_wf = _build_wf(workspace, ledger, crash=False)
    engine2 = WorkflowEngine(hitl_pause=False, effect_journal=_journal(tmp_path))
    await _run_resume(engine2, resumed_wf, steps)

    assert _ledger_count(ledger, "file") == 1, (
        f"file effect duplicated on resume: {_ledger_count(ledger, 'file')} rows (expected 1)"
    )
    assert _ledger_count(ledger, "http") == 1, "remote effect committed exactly once after resume"


def _journal(tmp_path):
    from fusion_cowork.engine.effect_journal import EffectJournal

    return EffectJournal(tmp_path / "effect_journal.db")


@pytest.mark.asyncio
async def test_completed_snapshot_steps_still_skipped(tmp_path, _crash_nodes):
    # canary: existing per-node skip semantics stay intact for completed snapshots
    workspace = tmp_path / "ws"
    workspace.mkdir()
    ledger = str(tmp_path / "effects.db")
    wf = _build_wf(workspace, ledger, crash=False)
    engine = WorkflowEngine(hitl_pause=False)
    steps = [
        {
            "node_id": "effect_node",
            "node_name": "crash_effect_node",
            "status": "success",
            "output_data": {"done": True},
        }
    ]
    await _run_resume(engine, wf, steps)
    assert _ledger_count(ledger, "file") == 0, "completed snapshot node must not re-execute"
    assert _ledger_count(ledger, "http") == 0, "completed snapshot node must not re-execute"
