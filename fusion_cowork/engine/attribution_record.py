"""issue #737: deterministic failure attribution record computed from execution receipts.

Unlike the MAST attribution (issue #571, LLM-based, opt-in) this record is computed
purely from receipts: the failed/denied steps, their delivered output keys, and the
workflow edge topology. No model call, no env gate — always computed for FAILED runs.
"""

import logging
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional, Set

from .workflow import Workflow, WorkflowExecution, WorkflowStep

logger = logging.getLogger(__name__)

SCHEMA = "attribution/v1"


def _fail_statuses(step: WorkflowStep) -> bool:
    from .node import NodeStatus

    return step.status in (NodeStatus.FAILED, NodeStatus.DENIED)


def _find_root(steps: List[WorkflowStep]) -> Optional[WorkflowStep]:
    for step in steps:
        if _fail_statuses(step):
            return step
    return None


def _downstream(workflow: Workflow, root_id: str) -> Set[str]:
    adj: Dict[str, List[str]] = {}
    for edge in workflow.edges:
        adj.setdefault(edge.source_id, []).append(edge.target_id)
    seen: Set[str] = set()
    queue = [root_id]
    while queue:
        cur = queue.pop(0)
        for nxt in adj.get(cur, []):
            if nxt not in seen and nxt != root_id:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _upstreams(workflow: Workflow, node_id: str) -> List[str]:
    return [e.source_id for e in workflow.edges if e.target_id == node_id]


def _receipt(step: WorkflowStep, workflow: Workflow, affected: Set[str]) -> Dict[str, Any]:
    from .node import NodeStatus

    output = step.output_data if isinstance(step.output_data, dict) else {}
    return {
        "node_id": step.node_id,
        "node_name": step.node_name,
        "status": step.status.value if hasattr(step.status, "value") else str(step.status),
        "affected": step.node_id in affected or _fail_statuses(step),
        "failure_class": step.failure_class or None,
        "error": (step.error or "")[:500] or None,
        "delivered_keys": sorted(output.keys()) if step.status == NodeStatus.SUCCESS else [],
        "consumed_from": _upstreams(workflow, step.node_id),
    }


def build_attribution_record(workflow: Workflow, execution: WorkflowExecution) -> Optional[Dict[str, Any]]:
    root = _find_root(execution.steps)
    if root is None:
        return None
    affected = _downstream(workflow, root.node_id)
    receipts = [_receipt(s, workflow, affected) for s in execution.steps if isinstance(s, WorkflowStep)]
    root_error = (root.error or "")[:500] or None
    record: Dict[str, Any] = {
        "schema": SCHEMA,
        "root": root.node_id,
        "root_name": root.node_name,
        "root_error": root_error,
        "root_failure_class": root.failure_class or None,
        "downstream_affected": sorted(affected),
        "upstream_healthy": [
            s.node_id
            for s in execution.steps
            if isinstance(s, WorkflowStep) and not _fail_statuses(s) and s.node_id not in affected
        ],
        "receipts": receipts,
        "computed_at": datetime.now(UTC).isoformat(),
    }
    logger.info(
        f"[attribution] run {execution.id}: root={root.node_id} "
        f"downstream={len(affected)} receipts={len(receipts)} (schema={SCHEMA}, issue #737)"
    )
    return record
