# issue #965: skipped gate_research must not break the deck_state data path.
# The office_research_deck template routed research's deck_state into
# plan_compile only through the approval gate's payload passthrough. When the
# gate is skip_if-skipped (research FAILED_SAFE), the gate produces no output,
# plan_compile falls back to triage's stale RESEARCHING deck_state, and the
# downstream FAILED_SAFE skip chain breaks — the run pauses on HITL with
# failed research underneath.
from __future__ import annotations

from fusion_cowork.engine.workflow import _resolve_node_input_data


def _deck_state(state: str) -> dict:
    return {
        "job_id": "deck-965",
        "user_prompt": "p",
        "trace_id": "t",
        "state": state,
        "route_mode": "deep_research",
    }


def _passed_data() -> dict:
    return {
        "triage": {"deck_state": _deck_state("RESEARCHING"), "route_mode": "deep_research"},
        "research": {"deck_state": _deck_state("FAILED_SAFE"), "job_id": "deck-965"},
        # gate_research deliberately absent: a skip_if-skipped node produces
        # no entry in passed_data.
    }


def _plan_compile_node(wf):
    return wf.nodes["plan_compile"]


def test_template_has_direct_research_to_plan_compile_data_edge():
    from fusion_cowork.templates import TemplateManager

    wf = TemplateManager().template_to_workflow("office_research_deck")
    assert wf is not None
    edges = [
        (e.source_id, e.target_id, e.source_output, e.target_input)
        for e in wf.edges
        if e.target_id == "plan_compile" and e.target_input == "deck_state"
    ]
    sources = {src for src, _, _, _ in edges}
    assert "research" in sources, f"plan_compile deck_state edges lack research: {edges}"


def test_plan_compile_receives_failed_safe_when_gate_skipped():
    from fusion_cowork.templates import TemplateManager

    wf = TemplateManager().template_to_workflow("office_research_deck")
    node = _plan_compile_node(wf)
    node_input, _ = _resolve_node_input_data(wf, "plan_compile", node, _passed_data())
    assert node_input["deck_state"]["state"] == "FAILED_SAFE"


def test_plan_compile_prefers_gate_payload_when_gate_ran():
    # When the gate actually ran, its payload passthrough is the approved
    # deck_state and must win over the direct research edge.
    from fusion_cowork.templates import TemplateManager

    wf = TemplateManager().template_to_workflow("office_research_deck")
    node = _plan_compile_node(wf)
    passed = _passed_data()
    passed["gate_research"] = {
        "approved": True,
        "payload": _deck_state("GATE_RESEARCH"),
    }
    node_input, _ = _resolve_node_input_data(wf, "plan_compile", node, passed)
    assert node_input["deck_state"]["state"] == "GATE_RESEARCH"


def test_plan_compile_falls_back_to_triage_when_research_skipped():
    # direct_authoring route: research and gate both skipped — triage's
    # deck_state (PLANNING_AST-bound) must still flow.
    from fusion_cowork.templates import TemplateManager

    wf = TemplateManager().template_to_workflow("office_research_deck")
    node = _plan_compile_node(wf)
    passed = {
        "triage": {"deck_state": _deck_state("RESEARCHING"), "route_mode": "direct_authoring"},
    }
    node_input, _ = _resolve_node_input_data(wf, "plan_compile", node, passed)
    assert node_input["deck_state"]["state"] == "RESEARCHING"
