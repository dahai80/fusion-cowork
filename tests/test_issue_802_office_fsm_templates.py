# issue #802: four universal office execution FSMs hosted as DAG workflow
# templates. State tables mirror fusion-office fsm.js; graph legality
# (illegal jumps like PREPARE_PROPOSAL -> EXECUTE_L2) is rejected by
# templates/office_fsm.py validation, never by a prompt.
from __future__ import annotations

import pytest

from fusion_cowork.templates.office_fsm import (
    OFFICE_FSM_IDS,
    OFFICE_FSM_TABLES,
    assert_legal_transition,
    assert_scenario_workflow,
    fsm_violations,
    legal_transition,
)
from fusion_cowork.templates.template_manager import TemplateManager


@pytest.fixture()
def manager():
    return TemplateManager()


def _body(manager: TemplateManager, template_id: str) -> dict:
    tpl = manager.get_template(template_id)
    assert tpl is not None, template_id
    return tpl["workflow"]


def test_four_fsm_templates_registered(manager):
    for fsm in OFFICE_FSM_IDS:
        tpl = manager.get_template(f"office_fsm_{fsm}")
        assert tpl is not None, fsm
        assert tpl["execution_fsm"] == fsm


def test_builtin_template_graphs_match_state_tables(manager):
    for fsm in OFFICE_FSM_IDS:
        body = _body(manager, f"office_fsm_{fsm}")
        assert fsm_violations(body, fsm) == [], (fsm, fsm_violations(body, fsm))


def test_illegal_l2_jump_rejected_by_code():
    with pytest.raises(ValueError, match="illegal FSM transition"):
        assert_legal_transition("propose_gate_l2", "PREPARE_PROPOSAL", "EXECUTE_L2")


def test_tampered_graph_reports_illegal_jump_edge(manager):
    body = _body(manager, "office_fsm_propose_gate_l2")
    tampered = {
        **body,
        "edges": [{"source_id": "PREPARE_PROPOSAL", "target_id": "EXECUTE_L2"}],
    }
    violations = fsm_violations(tampered, "propose_gate_l2")
    assert any("illegal jump edge PREPARE_PROPOSAL -> EXECUTE_L2" in v for v in violations)


def test_propose_gate_l2_structural_gate_and_audit(manager):
    body = _body(manager, "office_fsm_propose_gate_l2")
    nodes = {n["id"]: n for n in body["nodes"]}
    gate = nodes["AWAIT_HUMAN_L2"]
    assert gate["name"] == "approval_gate"
    assert gate["config"]["params"]["require_review"] is True
    execute = nodes["EXECUTE_L2"]
    assert execute["config"]["skip_if"] == [{"source": "AWAIT_HUMAN_L2", "path": "approved", "equals": False}]
    audit = nodes["AUDIT_LOG"]
    assert audit["name"] == "file_output"
    port_edges = [
        e for e in body["edges"] if e.get("source_id") == "AWAIT_HUMAN_L2" and e.get("target_id") == "AUDIT_LOG"
    ]
    assert port_edges and port_edges[0]["source_output"] == "payload"


def test_propose_gate_l2_confirmation_record_shape():
    code = _prepare_code()
    assert "'action'" in code and "'targets'" in code and "'reversible'" in code


def _prepare_code() -> str:
    manager = TemplateManager()
    body = _body(manager, "office_fsm_propose_gate_l2")
    node = next(n for n in body["nodes"] if n["id"] == "PREPARE_PROPOSAL")
    return node["config"]["params"]["code"]


def test_draft_audit_loop_revise_cap_bound(manager):
    tpl = manager.get_template("office_fsm_draft_audit_loop")
    rounds = tpl["params"]["properties"]["max_revise_rounds"]
    assert rounds["default"] == 2
    body = _body(manager, "office_fsm_draft_audit_loop")
    revise = next(n for n in body["nodes"] if n["id"] == "REVISE")
    assert revise["config"]["skip_if"] == [{"source": "AUDIT_CHECK", "path": "passed", "equals": True}]


def test_ingest_transform_is_deterministic_no_chat(manager):
    body = _body(manager, "office_fsm_ingest_transform")
    assert all(n["name"] not in ("ai_summarize", "ai_classify", "ai_generate_name") for n in body["nodes"])


def test_all_transitions_of_builtin_tables_legal():
    for fsm, table in OFFICE_FSM_TABLES.items():
        for i in range(len(table) - 1):
            assert legal_transition(fsm, table[i], table[i + 1])


def test_scenario_workflow_assembles_and_validates(manager):
    wf = manager.template_to_workflow(
        "office_fsm_retrieve_synthesize",
        {"query": "MLX unified memory", "max_results": 3},
    )
    assert wf is not None
    assert wf.validate() == []
    assert_scenario_workflow(
        {
            "nodes": [{"id": nid} for nid in wf.nodes],
            "edges": [
                {
                    "source_id": e.source_id,
                    "target_id": e.target_id,
                    "source_output": e.source_output,
                    "target_input": e.target_input,
                }
                for e in wf.edges
            ],
        },
        "retrieve_synthesize",
    )


def test_unknown_fsm_rejected():
    assert fsm_violations({"nodes": []}, "no_such_fsm") == ["unknown execution_fsm: no_such_fsm"]
