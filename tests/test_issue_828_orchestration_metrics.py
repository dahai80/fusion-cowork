"""Issue #828: workflow-orchestration capability evaluation axis (v1).

Contract (from the issue): telemetry-derived orchestration metrics per
workflow_id — steps-to-goal, retry fan-out, gate-pass latency, terminal
distribution (degradation-path correctness proxy) — computable from
existing run records, no new runner. Surfaced at
GET /api/metrics/orchestration for weekly eval reports.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fusion_cowork.benchmark.orchestration_metrics import compute_metrics
from fusion_cowork.server import web_api


def _record(workflow_id="wf-a", steps=None, terminal_class="delivered_ok", tokens=100):
    if steps is None:
        steps = [
            {"node_name": "research", "status": "success", "execution_time": 1.0, "attempt": 1},
            {"node_name": "gate_research", "status": "success", "execution_time": 2.0, "attempt": 1},
            {"node_name": "compile", "status": "success", "execution_time": 3.0, "attempt": 2},
        ]
    return {
        "workflow_id": workflow_id,
        "workflow_name": workflow_id,
        "status": "completed",
        "terminal_class": terminal_class,
        "tokens": tokens,
        "steps": steps,
    }


def test_steps_to_goal_averages_delivered_runs():
    metrics = compute_metrics([_record(), _record(steps=[])])
    wf = metrics["workflows"]["wf-a"]
    assert wf["runs"] == 2
    assert wf["steps_to_goal_mean"] == pytest.approx(1.5)


def test_retry_fanout_counts_extra_attempts():
    metrics = compute_metrics([_record()])
    wf = metrics["workflows"]["wf-a"]
    # attempt=2 on one step -> exactly one retry
    assert wf["retry_fanout_mean"] == pytest.approx(1 / 3)


def test_gate_pass_latency_uses_gate_node_execution_time():
    metrics = compute_metrics([_record()])
    wf = metrics["workflows"]["wf-a"]
    assert wf["gate_pass_latency_mean"] == pytest.approx(2.0)


def test_gate_latency_none_when_no_gate_nodes():
    steps = [{"node_name": "compile", "status": "success", "execution_time": 1.0, "attempt": 1}]
    wf = compute_metrics([_record(steps=steps)])["workflows"]["wf-a"]
    assert wf["gate_pass_latency_mean"] is None


def test_terminal_distribution_is_degradation_proxy():
    records = [_record(), _record(terminal_class="task_failed"), _record(terminal_class="delivered_ok")]
    wf = compute_metrics(records)["workflows"]["wf-a"]
    assert wf["terminal_class"]["delivered_ok"] == 2
    assert wf["terminal_class"]["task_failed"] == 1
    assert wf["delivered_rate"] == pytest.approx(2 / 3)


def test_unclassified_runs_excluded_from_steps_to_goal():
    records = [_record(), _record(terminal_class=None)]
    wf = compute_metrics(records)["workflows"]["wf-a"]
    assert wf["runs"] == 2
    assert wf["steps_to_goal_mean"] == pytest.approx(3.0)


def test_workflows_keyed_separately():
    metrics = compute_metrics([_record("wf-a"), _record("wf-b", steps=[])])
    assert set(metrics["workflows"]) == {"wf-a", "wf-b"}
    assert metrics["workflows"]["wf-b"]["steps_to_goal_mean"] == pytest.approx(0.0)


def test_empty_records():
    metrics = compute_metrics([])
    assert metrics == {"workflows": {}, "total_runs": 0}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "k-test")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    web_api._WEB_DIR = tmp_path / "web"
    app = web_api.create_web_app(
        dist_dir=tmp_path / "web",
        store_root=tmp_path / "store",
        space_data_dir=tmp_path / "space",
    )
    with TestClient(app, headers={"Authorization": "Bearer k-test"}) as c:
        yield c, app


def test_http_metrics_endpoint_aggregates_registry(client):
    c, app = client
    registry = app.state.run_registry
    registry._runs["run-1"] = _record("wf-a")
    registry._runs["run-2"] = _record("wf-b", steps=[])
    resp = c.get("/api/metrics/orchestration")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body["workflows"]) == {"wf-a", "wf-b"}
    assert body["total_runs"] == 2
    assert body["workflows"]["wf-a"]["retry_fanout_mean"] >= 0


def test_http_metrics_endpoint_empty_registry(client):
    c, _ = client
    resp = c.get("/api/metrics/orchestration")
    assert resp.status_code == 200
    assert resp.json() == {"workflows": {}, "total_runs": 0}
