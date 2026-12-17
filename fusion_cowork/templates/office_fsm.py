# issue #802: office-agent-1215 — host the four universal office execution FSMs
# as DAG workflow templates. State tables mirror fusion-office
# packages/ai-client/src/fsm.js (reference implementation; the L2 gate is
# structural, not prompt-level). A scenario declares `execution_fsm: <id>` and
# inherits the state flow; illegal jumps are rejected by graph validation here,
# never by a prompt.
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

OFFICE_FSM_TABLES: dict[str, tuple[str, ...]] = {
    "retrieve_synthesize": ("INIT", "RETRIEVE", "SYNTHESIZE", "CITE_CHECK", "DONE"),
    "draft_audit_loop": ("INIT", "PLAN", "DRAFT_L1", "AUDIT_CHECK", "REVISE", "COMMIT_ARTIFACT"),
    "propose_gate_l2": ("INIT", "PREPARE_PROPOSAL", "AWAIT_HUMAN_L2", "EXECUTE_L2", "AUDIT_LOG"),
    "ingest_transform": ("INGEST", "PARSE_OR_CONVERT", "EXTRACT_STRUCT", "COMMIT_ARTIFACT"),
}

OFFICE_FSM_IDS: tuple[str, ...] = tuple(OFFICE_FSM_TABLES)

# non-linear edges allowed beyond the linear chain (audit verdict branches).
# The DAG engine forbids cycles, so the revise loop is encoded as a bounded
# single revise pass (cap = max_revise_rounds param, harness-budget companion
# to fusion-harness#307) that feeds COMMIT_ARTIFACT directly.
_EXTRA_LEGAL_EDGES: dict[str, frozenset[tuple[str, str]]] = {
    "draft_audit_loop": frozenset(
        {("AUDIT_CHECK", "REVISE"), ("AUDIT_CHECK", "COMMIT_ARTIFACT"), ("REVISE", "COMMIT_ARTIFACT")}
    ),
    # consent decision is audited even when the human denies (no EXECUTE_L2)
    "propose_gate_l2": frozenset({("AWAIT_HUMAN_L2", "AUDIT_LOG")}),
}

# template id per FSM (1:1 builtin hosting)
OFFICE_FSM_TEMPLATE_IDS: dict[str, str] = {fsm: f"office_fsm_{fsm}" for fsm in OFFICE_FSM_IDS}


def legal_transition(fsm_id: str, from_state: str, to_state: str) -> bool:
    table = OFFICE_FSM_TABLES.get(fsm_id)
    if table is None:
        return False
    for i in range(len(table) - 1):
        if from_state == table[i] and to_state == table[i + 1]:
            return True
    return (from_state, to_state) in _EXTRA_LEGAL_EDGES.get(fsm_id, frozenset())


def assert_legal_transition(fsm_id: str, from_state: str, to_state: str) -> None:
    if not legal_transition(fsm_id, from_state, to_state):
        raise ValueError(
            f"illegal FSM transition {fsm_id}: {from_state} -> {to_state} "
            f"(allowed chain: {' -> '.join(OFFICE_FSM_TABLES[fsm_id])})"
        )


def fsm_violations(workflow_body: dict[str, Any], fsm_id: str) -> list[str]:
    # engine-level jump rejection: node ids must be exactly the state set and
    # every edge must be a legal transition of the FSM table.
    table = OFFICE_FSM_TABLES.get(fsm_id)
    if table is None:
        return [f"unknown execution_fsm: {fsm_id}"]
    violations: list[str] = []
    nodes = workflow_body.get("nodes")
    if not isinstance(nodes, list):
        return [f"{fsm_id}: workflow body has no nodes list"]
    node_ids = [str(n.get("id", "")) for n in nodes if isinstance(n, dict)]
    for state in table:
        if state not in node_ids:
            violations.append(f"{fsm_id}: missing state node {state}")
    for nid in node_ids:
        if nid not in table:
            violations.append(f"{fsm_id}: node {nid} is not a state of the FSM")
    edges = workflow_body.get("edges") or []
    for edge in edges:
        if not isinstance(edge, dict):
            violations.append(f"{fsm_id}: malformed edge {edge!r}")
            continue
        src, dst = str(edge.get("source_id", "")), str(edge.get("target_id", ""))
        if src in table and dst in table and not legal_transition(fsm_id, src, dst):
            violations.append(f"{fsm_id}: illegal jump edge {src} -> {dst}")
    return violations


def assert_scenario_workflow(workflow_body: dict[str, Any], fsm_id: str) -> None:
    violations = fsm_violations(workflow_body, fsm_id)
    if violations:
        raise ValueError("; ".join(violations))
