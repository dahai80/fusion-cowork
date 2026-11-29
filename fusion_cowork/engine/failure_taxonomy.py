# issue #656: failure taxonomy — every failed run carries a cause class in its
# record AT FAILURE TIME (not retro-doc), so monthly public postmortems aggregate
# real distributions. Six classes per the issue; deterministic classification
# (rule 5: no model decides the tag). When MAST attribution (#571) is present it
# wins — its clusters are the evidence-based verdict; keyword heuristics are the
# fallback for un-attributed runs.

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# The six cause classes tracked for the public failure library (M9).
CLASS_REQUIREMENT_AMBIGUITY = "requirement_ambiguity"
CLASS_TEMPLATE_GAP = "template_gap"
CLASS_MODEL_CAPABILITY = "model_capability"
CLASS_INFRA_FAULT = "infra_fault"
CLASS_TIMEOUT = "timeout"
CLASS_QUOTA = "quota"
CLASS_UNCLASSIFIED = "unclassified"

TAXONOMY_CLASSES = (
    CLASS_REQUIREMENT_AMBIGUITY,
    CLASS_TEMPLATE_GAP,
    CLASS_MODEL_CAPABILITY,
    CLASS_INFRA_FAULT,
    CLASS_TIMEOUT,
    CLASS_QUOTA,
)

# MAST cluster (issue #571) -> taxonomy class. MAST clusters not listed here
# fall through to the error-text heuristics.
_MAST_CLUSTER_MAP = {
    "specification_system_design": CLASS_REQUIREMENT_AMBIGUITY,
    "specification_grounding": CLASS_REQUIREMENT_AMBIGUITY,
    "inter_agent_misalignment": CLASS_TEMPLATE_GAP,
    "task_verification": CLASS_MODEL_CAPABILITY,
    "environment_interaction": CLASS_INFRA_FAULT,
}

# Deterministic keyword heuristics on the error text (checked in order; first
# match wins). Patterns are lowercase substring tests.
_TIMEOUT_PATTERNS = ("timeout", "timed out", "deadline exceeded", "asyncio.timeout")
_QUOTA_PATTERNS = ("quota", "rate limit", "429", "token limit", "budget exceeded", "hard_stop")
_INFRA_PATTERNS = (
    "connection refused",
    "connection reset",
    "econnrefused",
    "dns",
    "unreachable",
    "permission denied",
    "no space left",
    "oom",
    "killed",
    "service unavailable",
    "503",
    "502",
)
_AMBIGUITY_PATTERNS = ("ambiguous", "no objective", "missing objective", "underspecified", "unclear requirement")
_TEMPLATE_PATTERNS = ("no such node", "unknown node", "template", "node type", "not registered", "executor")


def classify_failure(error: str = "", attribution: Optional[Dict[str, Any]] = None) -> str:
    # MAST verdict first (evidence-based); fallback = ordered keyword heuristics.
    if attribution:
        cluster = str(attribution.get("cluster", "") or "")
        mapped = _MAST_CLUSTER_MAP.get(cluster)
        if mapped:
            return mapped
    text = str(error or "").lower()
    if not text:
        return CLASS_UNCLASSIFIED
    if any(p in text for p in _TIMEOUT_PATTERNS):
        return CLASS_TIMEOUT
    if any(p in text for p in _QUOTA_PATTERNS):
        return CLASS_QUOTA
    if any(p in text for p in _INFRA_PATTERNS):
        return CLASS_INFRA_FAULT
    if any(p in text for p in _AMBIGUITY_PATTERNS):
        return CLASS_REQUIREMENT_AMBIGUITY
    if any(p in text for p in _TEMPLATE_PATTERNS):
        return CLASS_TEMPLATE_GAP
    return CLASS_MODEL_CAPABILITY


def failure_tags_for_run(steps: List[Any], attribution: Optional[Dict[str, Any]] = None) -> List[str]:
    # Tags for a failed run: the class of the first failing step's error.
    # Deterministic single-tag (multi-tag per run stays out until the monthly
    # report shows a real need — simplicity first).
    for step in steps or []:
        err = getattr(step, "error", None)
        if err:
            return [classify_failure(err, attribution)]
    if attribution:
        mapped = _MAST_CLUSTER_MAP.get(str(attribution.get("cluster", "") or ""))
        if mapped:
            return [mapped]
    return [CLASS_UNCLASSIFIED]
