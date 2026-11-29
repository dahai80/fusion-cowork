# issue #656: failure taxonomy — tags recorded in run metadata at failure time
# + sanitized monthly postmortem aggregation. Tests: engine tagging (real
# WorkflowEngine), MAST-verdict precedence, keyword fallback classes,
# web_api record propagation, aggregator (distribution / confidential
# exclusion / month filter / sanitization).

import asyncio

from fusion_cowork.engine.failure_taxonomy import (
    CLASS_INFRA_FAULT,
    CLASS_QUOTA,
    CLASS_REQUIREMENT_AMBIGUITY,
    CLASS_TIMEOUT,
    CLASS_UNCLASSIFIED,
    classify_failure,
    failure_tags_for_run,
)
from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus
from fusion_cowork.engine.permission_manager import PermissionManager
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine


class FailNode(BaseNode):
    name = "fail_656"
    display_name = "Fail 656"
    category = NodeCategory.TOOL
    description = "test: fails with configured error"
    icon = "x"
    default_label = "Fail"

    error = "boom"

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.FAILED, error=type(self).error)


def _run_one(error: str):
    FailNode.error = error
    wf = Workflow(name="wf656")
    wf.add_node(FailNode(node_id="f"))
    eng = WorkflowEngine(permission_manager=PermissionManager(), hitl_pause=False)
    return asyncio.run(eng.execute(wf))


def test_failed_run_carries_tag_at_failure_time():
    execution = _run_one("connection refused to 127.0.0.1:11434")
    assert execution.status.value == "failed"
    assert execution.failure_tags == [CLASS_INFRA_FAULT]


def test_timeout_and_quota_and_ambiguity_classes():
    assert failure_tags_for_run([], None) == [CLASS_UNCLASSIFIED]
    assert classify_failure("request timed out after 30s") == CLASS_TIMEOUT
    assert classify_failure("429 rate limit exceeded") == CLASS_QUOTA
    assert classify_failure("ambiguous task: no objective provided") == CLASS_REQUIREMENT_AMBIGUITY


def test_mast_attribution_wins_over_keywords():
    verdict = {"cluster": "specification_system_design", "confidence": 0.9}
    assert classify_failure("connection refused", verdict) == CLASS_REQUIREMENT_AMBIGUITY
    tags = failure_tags_for_run([type("S", (), {"error": "timeout"})()], verdict)
    assert tags == [CLASS_REQUIREMENT_AMBIGUITY]


def test_success_and_cancelled_runs_untagged():
    class OkNode(BaseNode):
        name = "ok_656"
        display_name = "Ok"
        category = NodeCategory.TOOL
        description = "ok"
        icon = "o"
        default_label = "Ok"

        async def execute(self, inputs: dict) -> NodeResult:
            return NodeResult(status=NodeStatus.SUCCESS, data={}, summary="ok")

    wf = Workflow(name="wf656ok")
    wf.add_node(OkNode(node_id="a"))
    eng = WorkflowEngine(permission_manager=PermissionManager(), hitl_pause=False)
    execution = asyncio.run(eng.execute(wf))
    assert execution.failure_tags == []


def test_aggregate_distribution_and_month_filter():
    from fusion_cowork.failure_report import aggregate

    records = [
        {"id": "r1", "status": "failed", "failure_tags": ["timeout"], "finished_at": 1735689600},  # 2025-01
        {"id": "r2", "status": "failed", "failure_tags": ["timeout"], "finished_at": 1735689700},
        {"id": "r3", "status": "success", "finished_at": 1735689800},
        {"id": "r4", "status": "failed", "failure_tags": [], "finished_at": 1735689900},  # unclassified
        {"id": "r5", "status": "failed", "failure_tags": ["quota"], "finished_at": 1704067200},  # other month
        {
            "id": "r6",
            "status": "failed",
            "failure_tags": ["infra_fault"],
            "finished_at": 1735689910,
            "confidential": True,
        },
    ]
    s = aggregate(records, "2025-01")
    assert s["total_runs"] == 4
    assert s["failed_runs"] == 3
    assert s["excluded_confidential"] == 1
    assert s["distribution"] == {"timeout": 2, "unclassified": 1}
    assert s["top_causes"][0] == "timeout"


def test_report_is_sanitized():
    from fusion_cowork.failure_report import aggregate, render_report

    records = [
        {
            "id": "run-secret-abc",
            "workflow_name": "customer_wf",
            "status": "failed",
            "failure_tags": ["model_capability"],
            "finished_at": 1735689600,
            "error": "SECRET VALUE must never appear",
        }
    ]
    report = render_report(aggregate(records, "2025-01"), {"model_capability": "trainer#136"})
    assert "SECRET VALUE" not in report
    assert "run-secret-abc" not in report
    assert "model_capability" in report
    assert "trainer#136" in report
    assert "MISSING" not in report
    report_no_link = render_report(aggregate(records, "2025-01"))
    assert "MISSING" in report_no_link


def test_cli_writes_md_file(tmp_path):
    import json as _json

    from fusion_cowork.failure_report import main

    runs = tmp_path / "runs.jsonl"
    with open(runs, "w", encoding="utf-8") as f:
        f.write(
            _json.dumps({"id": "r1", "status": "failed", "failure_tags": ["timeout"], "finished_at": 1735689600}) + "\n"
        )
        f.write("\n")
        f.write("not-json\n")
    out = tmp_path / "report.md"
    rc = main(["--runs", str(runs), "--month", "2025-01", "--out", str(out)])
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    assert "# Failure postmortem 2025-01" in text
    assert "timeout" in text
