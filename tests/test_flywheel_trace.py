import json
from types import SimpleNamespace

import pytest

from fusion_cowork.engine.workflow import NodeStatus, WorkflowEngine


@pytest.fixture(autouse=True)
def isolated_flywheel(tmp_path, monkeypatch):
    monkeypatch.delenv("FUSION_FLYWHEEL_TRACE", raising=False)
    monkeypatch.setenv("FUSION_FLYWHEEL_DIR", str(tmp_path / "flywheel"))


def _read_records(tmp_path, subdir):
    root = tmp_path / "flywheel" / subdir
    out = []
    for f in sorted(root.glob("*.jsonl")):
        out.extend(json.loads(line) for line in f.read_text().splitlines() if line)
    return out


def _stub_execution(status_value="success", denied=0):
    steps = [
        SimpleNamespace(
            node_name="shell_exec",
            status=NodeStatus.SUCCESS,
            tokens={"prompt_tokens": 10, "completion_tokens": 5},
            error=None,
        ),
        SimpleNamespace(
            node_name="filter_rows",
            status=NodeStatus.DENIED if denied else NodeStatus.SUCCESS,
            tokens=None,
            error="denied by permission" if denied else None,
        ),
    ]
    return SimpleNamespace(
        status=SimpleNamespace(value=status_value),
        total_time=1.5,
        steps=steps,
        terminal_class="delivered_ok",
    )


def _stub_workflow():
    return SimpleNamespace(id="wf-1", name="demo")


def test_emit_clean_trace(tmp_path):
    eng = WorkflowEngine()
    eng._emit_flywheel_trace("exec_1", _stub_workflow(), _stub_execution())
    records = _read_records(tmp_path, "traces")
    assert len(records) == 1
    rec = records[0]
    assert rec["run_id"] == "exec_1"
    assert rec["workflow_name"] == "demo"
    assert rec["status"] == "success"
    assert rec["node_names"] == ["filter_rows", "shell_exec"]
    assert rec["token_usage"]["prompt_tokens"] == 10
    assert rec["provenance"]["permission_denied_count"] == 0
    assert rec["provenance"]["has_tainted_input"] is False
    assert not _read_records(tmp_path, "quarantine")


def test_emit_denied_trace_quarantines(tmp_path):
    eng = WorkflowEngine()
    eng._emit_flywheel_trace("exec_2", _stub_workflow(), _stub_execution(denied=1))
    records = _read_records(tmp_path, "quarantine")
    assert len(records) == 1
    assert records[0]["provenance"]["permission_denied_count"] == 1
    assert not _read_records(tmp_path, "traces")


def test_emit_opt_out_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_FLYWHEEL_TRACE", "off")
    eng = WorkflowEngine()
    eng._emit_flywheel_trace("exec_3", _stub_workflow(), _stub_execution())
    assert not (tmp_path / "flywheel").exists()


def test_emit_survives_emitter_error(tmp_path, monkeypatch):
    eng = WorkflowEngine()
    monkeypatch.setenv("FUSION_FLYWHEEL_DIR", str(tmp_path / "bad"))
    (tmp_path / "bad").write_text("not-a-dir-blocker")
    eng._emit_flywheel_trace("exec_4", _stub_workflow(), _stub_execution())
    eng._trace_emitter = None


def test_emit_v2_messages_trainable(tmp_path):
    ex = _stub_execution()
    ex.result_summary = "Workflow 'demo' execution finished: 2/2 nodes succeeded"
    eng = WorkflowEngine()
    eng._emit_flywheel_trace("exec_v2a", _stub_workflow(), ex, {"task": "organize downloads"})
    records = _read_records(tmp_path, "traces")
    assert len(records) == 1
    rec = records[0]
    assert rec["messages"][0] == {"role": "user", "content": "organize downloads"}
    assert "2/2 nodes succeeded" in rec["messages"][1]["content"]
    assert rec["provenance"]["has_tainted_input"] is False


def test_emit_v2_taint_node_quarantines(tmp_path):
    ex = _stub_execution()
    ex.result_summary = "done"
    ex.steps.append(
        SimpleNamespace(
            node_name="fetch_url",
            status=NodeStatus.SUCCESS,
            tokens=None,
            error=None,
        )
    )
    eng = WorkflowEngine()
    eng._emit_flywheel_trace("exec_v2b", _stub_workflow(), ex, {"task": "go"})
    records = _read_records(tmp_path, "quarantine")
    assert len(records) == 1
    assert records[0]["provenance"]["has_tainted_input"] is True
    assert not _read_records(tmp_path, "traces")


def test_emit_v2_no_summary_keeps_metadata_only(tmp_path):
    eng = WorkflowEngine()
    eng._emit_flywheel_trace("exec_v2c", _stub_workflow(), _stub_execution(), {"task": "x"})
    records = _read_records(tmp_path, "traces")
    assert len(records) == 1
    assert records[0]["messages"] == []
