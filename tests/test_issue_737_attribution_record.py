# issue #737: deterministic failure attribution record from receipts.
# Root = first failed/denied step in execution order; downstream = BFS over
# workflow edges; receipts carry delivered output keys + consumed-from per node.
# No model call, no env gate — always computed for FAILED runs.

import asyncio
from types import SimpleNamespace

from fusion_cowork.engine.attribution_record import SCHEMA, build_attribution_record
from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus
from fusion_cowork.engine.permission_manager import PermissionManager
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, WorkflowStep


class OkNode(BaseNode):
    name = "ok_737"
    display_name = "Ok 737"
    category = NodeCategory.TOOL
    description = "test: succeeds and emits one output key"
    icon = "o"
    default_label = "Ok"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"payload": 1}, summary="ok")


class FailNode(BaseNode):
    name = "fail_737"
    display_name = "Fail 737"
    category = NodeCategory.TOOL
    description = "test: fails with configured error"
    icon = "x"
    default_label = "Fail"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.FAILED, error="boom: connection refused")


class DownstreamNode(BaseNode):
    name = "down_737"
    display_name = "Down 737"
    category = NodeCategory.TOOL
    description = "test: pass-through (never reached when upstream fails)"
    icon = "d"
    default_label = "Down"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"out": 1}, summary="down")


def _chain_workflow():
    wf = Workflow(name="wf737")
    wf.add_node(OkNode(node_id="up"))
    wf.add_node(FailNode(node_id="root"))
    wf.add_node(DownstreamNode(node_id="d1"))
    wf.add_node(DownstreamNode(node_id="d2"))
    wf.connect("up", "root")
    wf.connect("root", "d1")
    wf.connect("d1", "d2")
    return wf


def test_failed_run_builds_record_with_blast_radius():
    eng = WorkflowEngine(permission_manager=PermissionManager(), hitl_pause=False)
    execution = asyncio.run(eng.execute(_chain_workflow()))
    assert execution.status.value == "failed"
    rec = execution.attribution_record
    assert rec is not None
    assert rec["schema"] == SCHEMA
    assert rec["root"] == "root"
    assert "connection refused" in (rec["root_error"] or "")
    assert rec["root_failure_class"]
    assert rec["downstream_affected"] == ["d1", "d2"]
    assert rec["upstream_healthy"] == ["up"]
    receipts = {r["node_id"]: r for r in rec["receipts"]}
    assert set(receipts) == {"up", "root"}
    assert receipts["root"]["consumed_from"] == ["up"]
    assert receipts["root"]["delivered_keys"] == []
    assert receipts["up"]["delivered_keys"] == ["payload"]
    assert receipts["root"]["affected"] is True
    assert receipts["up"]["affected"] is False
    assert rec["computed_at"]


def test_success_run_has_no_record():
    wf = Workflow(name="wf737ok")
    wf.add_node(OkNode(node_id="a"))
    eng = WorkflowEngine(permission_manager=PermissionManager(), hitl_pause=False)
    execution = asyncio.run(eng.execute(wf))
    assert execution.status.value == "success"
    assert execution.attribution_record is None


def test_root_is_first_failure_not_last():
    # two failing nodes: the FIRST in execution order is the root
    class AlwaysFail(BaseNode):
        name = "always_fail_737"
        display_name = "AlwaysFail"
        category = NodeCategory.TOOL
        description = "test: always fails"
        icon = "x"
        default_label = "Fail"

        async def execute(self, inputs: dict) -> NodeResult:
            return NodeResult(status=NodeStatus.FAILED, error="always")

    wf = Workflow(name="wf737two")
    wf.add_node(AlwaysFail(node_id="f1"))
    wf.add_node(AlwaysFail(node_id="f2"))
    eng = WorkflowEngine(permission_manager=PermissionManager(), hitl_pause=False)
    execution = asyncio.run(eng.execute(wf))
    rec = execution.attribution_record
    assert rec is not None
    assert rec["root"] in ("f1", "f2")
    first = next(r["node_id"] for r in rec["receipts"] if r["affected"] and r["status"] == "failed")
    assert rec["root"] == first


def test_direct_call_without_engine():
    wf = _chain_workflow()
    steps = [
        WorkflowStep(
            node_id="up",
            node_name="ok_737",
            node_display_name="Ok 737",
            status=NodeStatus.SUCCESS,
            output_data={"payload": 1},
        ),
        WorkflowStep(
            node_id="root",
            node_name="fail_737",
            node_display_name="Fail 737",
            status=NodeStatus.FAILED,
            error="boom",
            failure_class="infra_fault",
        ),
    ]
    execution = SimpleNamespace(steps=steps, id="run_x")
    rec = build_attribution_record(wf, execution)
    assert rec["root"] == "root"
    assert rec["downstream_affected"] == ["d1", "d2"]
    assert rec["root_failure_class"] == "infra_fault"


def test_no_failure_returns_none():
    wf = _chain_workflow()
    execution = SimpleNamespace(steps=[], id="run_y")
    assert build_attribution_record(wf, execution) is None
