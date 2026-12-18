# issue #858: RunGate calibration — caps derived from the pre-run spend
# estimate (#779) + budget headroom instead of static env, with env override
# preserved (absent env = calibrated value, set env = legacy static), and a
# holdout replay that promotes calibrated caps only when the replay shows no
# regression in completed-run rate.

from __future__ import annotations

import pytest

from fusion_cowork.engine.gate_calibration import calibrate_gate, calibrated_caps, calibration_inputs
from fusion_cowork.engine.gate_holdout import replay_holdout
from fusion_cowork.engine.run_gate import RunGate


def test_calibrated_caps_from_budget_headroom():
    # budget $10, mean run $1 → 10 runs of headroom, 50% utilization → 5 running
    caps = calibrated_caps(mean_spend_usd=1.0, budget_usd=10.0)
    assert caps == {"max_running": 5, "max_pending": 10, "source": "calibrated"}


def test_calibrated_caps_clamped_to_ceiling():
    caps = calibrated_caps(mean_spend_usd=0.0001, budget_usd=1000.0, ceiling=8)
    assert caps["max_running"] == 8
    assert caps["max_pending"] == 16


def test_calibrated_caps_floor_of_one():
    caps = calibrated_caps(mean_spend_usd=100.0, budget_usd=1.0)
    assert caps["max_running"] == 1
    assert caps["max_pending"] == 2


def test_calibrated_caps_not_estimable():
    assert calibrated_caps(mean_spend_usd=0.0, budget_usd=10.0) is None
    assert calibrated_caps(mean_spend_usd=1.0, budget_usd=0.0) is None


def test_calibrate_gate_applies_when_env_absent(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_MAX_RUNNING_RUNS", raising=False)
    monkeypatch.delenv("FUSION_COWORK_MAX_PENDING_RUNS", raising=False)
    gate = RunGate()
    result = calibrate_gate(gate, mean_spend_usd=1.0, budget_usd=10.0)
    assert result["applied"] is True
    status = gate.status()
    assert status["max_running"] == 5
    assert status["max_pending"] == 10
    assert status["cap_source"] == "calibrated"


def test_calibrate_gate_env_override_wins(monkeypatch):
    # legacy static env stays authoritative when explicitly set
    monkeypatch.setenv("FUSION_COWORK_MAX_RUNNING_RUNS", "3")
    gate = RunGate.from_env()
    result = calibrate_gate(gate, mean_spend_usd=1.0, budget_usd=10.0)
    assert result["applied"] is False
    assert result["reason"] == "env_override"
    assert gate.status()["max_running"] == 3


def test_calibration_inputs_from_engine_history():
    class Exec:
        def __init__(self, tokens):
            self.steps = [type("S", (), {"tokens": tokens})()]

    class Engine:
        def list_executions(self, limit=100):
            return [Exec({"total_tokens": 1_000_000}), Exec({"total_tokens": 3_000_000})]

    inputs = calibration_inputs(Engine(), price_per_mtok=2.0, budget_usd=40.0)
    # mean 2M tokens × $2/MTok = $4 per run; budget $40 → headroom 10
    assert inputs["estimable"] is True
    assert inputs["mean_spend_usd"] == pytest.approx(4.0)
    assert inputs["budget_usd"] == pytest.approx(40.0)


def test_calibration_inputs_not_estimable_without_history():
    class Engine:
        def list_executions(self, limit=100):
            return []

    inputs = calibration_inputs(Engine(), price_per_mtok=2.0, budget_usd=40.0)
    assert inputs["estimable"] is False
    assert inputs["reason"] == "no_token_history"


def test_holdout_replay_promotes_without_regression():
    # 6 delivered_ok runs, all overlapping pairs — a cap of 4 admits them all
    records = [{"key": "k", "terminal_class": "delivered_ok", "started_at": i, "finished_at": i + 2} for i in range(6)]
    report = replay_holdout(records, max_running=4, max_pending=0)
    assert report["regressions"] == 0
    assert report["promote"] is True
    assert report["legacy_completed"] == 6
    assert report["calibrated_completed"] == 6


def test_holdout_replay_blocks_promotion_on_regression():
    # overlapping window of 6 concurrent runs; cap 4 rejects the last 2, and
    # one of the rejected runs historically completed → regression, no promote
    records = [
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 0, "finished_at": 10},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 1, "finished_at": 11},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 2, "finished_at": 12},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 3, "finished_at": 13},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 4, "finished_at": 14},
        {"key": "k", "terminal_class": "task_failed", "started_at": 5, "finished_at": 15},
    ]
    report = replay_holdout(records, max_running=4, max_pending=0)
    assert report["regressions"] == 1
    assert report["promote"] is False
    assert report["calibrated_completed"] == 4
    assert report["rejected"] == 2


def test_holdout_replay_pending_absorbs_burst_without_regression():
    # same burst but with a pending queue of 2: nobody is rejected, nothing completes
    # later than its historical outcome window — promotion stays safe
    records = [
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 0, "finished_at": 10},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 1, "finished_at": 11},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 2, "finished_at": 12},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 3, "finished_at": 13},
        {"key": "k", "terminal_class": "delivered_ok", "started_at": 4, "finished_at": 14},
    ]
    report = replay_holdout(records, max_running=4, max_pending=2)
    assert report["regressions"] == 0
    assert report["promote"] is True
