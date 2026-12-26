"""Issue #831: Worst-Day resilience — checkpointed resume + AST migration hook.

Contract (from the issue):
- checkpointed resume: every FSM transition already persists DeckJobState;
  on restart a phase node must recover from the last checkpointed state
  (not INIT_TRIAGE) and must not clobber accumulated context
- AST schema migration: a registered v1 -> v2 migration hook applies to an
  in-flight job mid-flight without dropping work
- bounded admission (item 2 of the issue) shipped with #855 RunGate
"""

from __future__ import annotations

import copy

import pytest

from fusion_cowork.deck_pipeline import DeckJobState, JobState, ast_migration
from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
from fusion_cowork.engine.node import NodeConfig, NodeStatus
from fusion_cowork.nodes.deck import _base as deck_base
from fusion_cowork.nodes.deck._base import DeckPhaseNode
from tests.test_issue_800_deck_pipeline import FakeHarness, FakeOffice, FakeStudio


def _checkpoint_state() -> DeckJobState:
    # a job that crashed mid-RESEARCHING: triage + one research round done
    return DeckJobState(
        job_id="job-831",
        user_prompt="Build a research deck",
        route_mode="deep_research",
        state=JobState.RESEARCHING,
        deck_schema={"theme": "tech_dark"},
        research_dossier={"sections": [{"title": "Research", "content": "Evidence"}], "citations": []},
        current_ast={"slides": [{"slide_id": "s1", "ast_version": 1}]},
        ast_version="1",
    )


class _MemoryStore(CoworkRunStateStore):
    def __init__(self, seed: DeckJobState | None = None):
        super().__init__(run_id="run-831")
        self.seed = seed

    async def load(self, job_id):
        if self.seed is not None:
            return copy.deepcopy(self.seed)
        return None

    async def save(self, state):
        self.seed = copy.deepcopy(state)


class _FakeOffice(FakeOffice):
    async def aclose(self):
        self.calls.append(("aclose",))


class _PhaseNode(DeckPhaseNode):
    name = "deck_test_phase"

    def __init__(self, phase_states):
        super().__init__(node_id="n1", config=NodeConfig(params={}))
        self._phase_states = phase_states

    async def execute(self, inputs):
        return await self._execute_phase(inputs, self._phase_states)


def _wire_fakes(monkeypatch, store):
    office, studio, harness = _FakeOffice(), FakeStudio(), FakeHarness()
    monkeypatch.setattr(deck_base, "OfficeHttpAdapter", lambda **kw: office)
    monkeypatch.setattr(deck_base, "StudioRoleAdapter", lambda **kw: studio)
    monkeypatch.setattr(deck_base, "HarnessLocalAdapter", lambda: harness)
    monkeypatch.setattr(deck_base, "CoworkRunStateStore", lambda run_id: store)
    return office, studio, harness


@pytest.mark.asyncio
async def test_resume_keeps_checkpointed_context_not_fresh_state(monkeypatch):
    # crash mid-RESEARCHING, workflow re-dispatches the research node with a
    # fresh deck_state payload: the node must resume from the checkpoint
    # (dossier preserved) instead of the empty passed-in state
    store = _MemoryStore(seed=_checkpoint_state())
    office, studio, _ = _wire_fakes(monkeypatch, store)
    node = _PhaseNode((JobState.RESEARCHING, JobState.GATE_RESEARCH))
    result = await node.execute(
        {"deck_state": DeckJobState(job_id="job-831", user_prompt="x").model_dump(mode="json"), "run_id": "run-831"}
    )
    assert result.status == NodeStatus.SUCCESS
    out = DeckJobState(**result.data["deck_state"])
    assert out.state == JobState.PLANNING_AST
    assert out.research_dossier is not None, "accumulated dossier must survive the resume"
    assert studio.calls, "research handler must run from the checkpointed state"


@pytest.mark.asyncio
async def test_triage_node_passes_through_advanced_checkpoint(monkeypatch):
    # checkpoint already at RESEARCHING: the triage node (INIT_TRIAGE phase)
    # must not rewind to INIT_TRIAGE nor re-fetch the deck schema
    store = _MemoryStore(seed=_checkpoint_state())
    office, studio, _ = _wire_fakes(monkeypatch, store)
    node = _PhaseNode((JobState.INIT_TRIAGE,))
    result = await node.execute(
        {"deck_state": DeckJobState(job_id="job-831", user_prompt="x").model_dump(mode="json"), "run_id": "run-831"}
    )
    assert result.status == NodeStatus.SUCCESS
    out = DeckJobState(**result.data["deck_state"])
    assert out.state == JobState.RESEARCHING
    assert not any(c[0] == "get_deck_schema" for c in office.calls), "no INIT_TRIAGE re-execution"


@pytest.mark.asyncio
async def test_no_checkpoint_runs_fresh(monkeypatch):
    store = _MemoryStore(seed=None)
    office, studio, _ = _wire_fakes(monkeypatch, store)
    node = _PhaseNode((JobState.RESEARCHING, JobState.GATE_RESEARCH))
    fresh = DeckJobState(job_id="job-831", user_prompt="x", state=JobState.RESEARCHING)
    result = await node.execute({"deck_state": fresh.model_dump(mode="json"), "run_id": "run-831"})
    assert result.status == NodeStatus.SUCCESS
    out = DeckJobState(**result.data["deck_state"])
    assert out.state == JobState.PLANNING_AST
    assert any(c[0] == "run_researcher" for c in studio.calls)


@pytest.mark.asyncio
async def test_orchestrator_applies_registered_ast_migration(monkeypatch):
    monkeypatch.setattr(ast_migration, "_MIGRATIONS", {})
    calls = []

    def _v1_to_v2(state):
        calls.append(state.ast_version)
        for slide in (state.current_ast or {}).get("slides", []):
            slide["layout"] = "v2_default"
        state.ast_version = "2"

    ast_migration.register_migration("1", "2", _v1_to_v2)
    state = _checkpoint_state()
    store = _MemoryStore(seed=None)
    orchestrator = DeckOrchestrator(office=FakeOffice(), studio=FakeStudio(), harness=FakeHarness(), store=store)
    await orchestrator.run_phase(state, (JobState.RESEARCHING, JobState.GATE_RESEARCH))
    assert state.ast_version == "2"
    assert state.current_ast["slides"][0]["layout"] == "v2_default"
    assert calls == ["1"]


@pytest.mark.asyncio
async def test_ast_migration_walks_the_chain(monkeypatch):
    monkeypatch.setattr(ast_migration, "_MIGRATIONS", {})
    order = []
    ast_migration.register_migration("1", "2", lambda s: (order.append("1->2"), setattr(s, "ast_version", "2")))
    ast_migration.register_migration("2", "3", lambda s: (order.append("2->3"), setattr(s, "ast_version", "3")))
    state = _checkpoint_state()
    state.ast_version = "1"
    ast_migration.migrate_state(state)
    assert order == ["1->2", "2->3"]
    assert state.ast_version == "3"


def test_migrate_state_noop_when_current():
    state = _checkpoint_state()
    state.ast_version = ast_migration.CURRENT_AST_VERSION
    ast_migration.migrate_state(state)
    assert state.ast_version == ast_migration.CURRENT_AST_VERSION
