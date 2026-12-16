# issue #823: office_research_deck workflow site dispatch — end-to-end coverage
# for the FSM-to-DAG split, adapter wiring, trace propagation, and human gates.

from __future__ import annotations


def test_deck_job_state_carries_trace_id_and_gates_human():
    from fusion_cowork.deck_pipeline.state import DeckJobState

    s = DeckJobState(job_id="j1", user_prompt="p")
    assert s.trace_id == ""
    assert s.gates_human is False
    s2 = DeckJobState(job_id="j2", user_prompt="p", trace_id="t-1", gates_human=True)
    assert s2.trace_id == "t-1"
    assert s2.gates_human is True
