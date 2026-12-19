from __future__ import annotations

from unittest.mock import patch

from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
from tests.test_issue_800_deck_pipeline import FakeHarness, FakeOffice, FakeStore, FakeStudio


def _pipeline():
    return DeckOrchestrator(FakeOffice(), FakeStudio(), FakeHarness(), FakeStore())


async def test_inter_phase_human_wait_does_not_consume_wall_budget():
    state = DeckJobState(
        job_id="job-872-wait",
        user_prompt="p",
        state=JobState.RESEARCHING,
        started_monotonic=1.0,
        budget={"max_wall_sec": 5},
    )
    orchestrator = _pipeline()
    with patch("fusion_cowork.deck_pipeline.orchestrator.time.monotonic", return_value=600.0):
        await orchestrator.run_phase(state, [JobState.RESEARCHING])
    assert state.state == JobState.GATE_RESEARCH
    assert "L3_GLOBAL_BUDGET_EXHAUSTED" not in state.degradation_flags
    with patch("fusion_cowork.deck_pipeline.orchestrator.time.monotonic", return_value=1200.0):
        await orchestrator.run_phase(state, [JobState.GATE_RESEARCH])
    assert state.state == JobState.PLANNING_AST
    assert "L3_GLOBAL_BUDGET_EXHAUSTED" not in state.degradation_flags


async def test_active_time_accumulates_across_phases_and_still_fails_closed():
    state = DeckJobState(
        job_id="job-872-active",
        user_prompt="p",
        state=JobState.RESEARCHING,
        started_monotonic=100.0,
        budget={"max_wall_sec": 5},
    )
    orchestrator = _pipeline()
    with patch("fusion_cowork.deck_pipeline.orchestrator.time.monotonic", side_effect=[100.0, 104.0, 104.0]):
        await orchestrator.run_phase(state, [JobState.RESEARCHING])
    assert state.state == JobState.GATE_RESEARCH
    assert state.active_wall_sec == 4.0
    with patch("fusion_cowork.deck_pipeline.orchestrator.time.monotonic", side_effect=[200.0, 206.0, 206.0]):
        await orchestrator.run_phase(state, [JobState.GATE_RESEARCH])
    assert state.state == JobState.FAILED_SAFE
    assert "L3_GLOBAL_BUDGET_EXHAUSTED" in state.degradation_flags


async def test_single_run_enforces_active_wall_budget():
    from tests.test_issue_800_deck_pipeline import make_pipeline

    state, orchestrator, *_ = make_pipeline()
    state.budget.max_wall_sec = 5
    with patch("fusion_cowork.deck_pipeline.orchestrator.time.monotonic", side_effect=[1.0, 7.0, 7.0]):
        result = await orchestrator.run(state)
    assert result.status == JobState.FAILED_SAFE
    assert "L3_GLOBAL_BUDGET_EXHAUSTED" in result.degradation_flags
