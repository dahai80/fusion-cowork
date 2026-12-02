"""Retry-amplification advisory for model-executing nodes (factory-theory T8).

Retry semantics protect only honest failures: an honest failure report
triggers a retry (no flag), while a fabrication asserts success and stops
the loop. Each retry therefore multiplies the per-stage fabrication
opportunity by (1-f)*q — for n attempts the silent-failure probability is
q*f*sum((1-f)^k * q^k, k=0..n-1), strictly increasing in n whenever f > 0.
Retry budgets are not an integrity mechanism; they must be paired with
report grounding, not substituted for it.

Advisory only: warns when model-executing nodes carry retries without any
report-integrity gate in the workflow.
"""

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def is_model_executing(node: Any) -> bool:
    """True when the node's execution involves an LLM (fabrication-capable):
    agent executor, a configured model, or an AI-category node."""
    executor = getattr(getattr(node, "config", None), "executor", "") or ""
    if executor == "agent":
        return True
    if getattr(getattr(node, "config", None), "model", ""):
        return True
    return getattr(node, "category", None) is not None and getattr(node.category, "value", "") == "ai_processing"


def retry_amplification_warnings(model_nodes: Dict[str, int], has_integrity_gate: bool) -> List[str]:
    """Advisory warnings for model-executing nodes with retry budgets.

    model_nodes: node label/id -> max_retries (only nodes that execute an
    LLM and can fabricate). has_integrity_gate: whether the workflow/run
    wires a report-integrity check (report_grounding gate or equivalent).
    """
    retried = {node: n for node, n in model_nodes.items() if n and n > 0}
    if not retried or has_integrity_gate:
        return []
    worst = max(retried.values())
    msg = (
        f"retry-amplification advisory: {len(retried)} model-executing node(s) carry retry budgets "
        f"(max_retries up to {worst}: {', '.join(sorted(retried))}) but no report-integrity gate "
        "is wired; retries protect only honest failures — each retry multiplies the fabrication "
        "opportunity by (1-f)*q, so ungrounded retry loops amplify silent fabrication (n attempts "
        "give q*f*sum(((1-f)*q)^k, k=0..n-1)). Pair retries with report grounding or accept the "
        "amplified silent-failure rate"
    )
    warnings = [msg]
    logger.warning("retry-advisory: %s", msg)
    return warnings


__all__ = ["retry_amplification_warnings"]
