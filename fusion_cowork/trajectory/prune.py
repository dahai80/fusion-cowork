import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# exp/plan-prune: dead-branch elimination for compiled plans. An LLM-extracted
# plan step with a `when` condition that is never satisfied anywhere in the
# source evidence is a step that never executed in the trajectory the plan was
# compiled from — a condition the model invented beyond the observed data
# (fusion-horizon v18 evidence, factory-research/experiments/long-horizon,
# results_v18.json: 7/25 consensus-plan steps had gte thresholds above any
# reachable score; removing them left strict success, artifact value and
# executed-step count identical across all 13 fault seeds — pure plan bloat,
# -28% plan size for free). The check is deterministic (no LLM): resolve the
# condition var against the evidence outputs and test the comparison operator.
# Steps whose source node is absent from the evidence are kept (cannot judge),
# as are conditions with no comparison operator. Opt-in via
# FUSION_COWORK_PLAN_PRUNE=1, default OFF — zero behavior change when unset.

_PRUNE_ENV = "FUSION_COWORK_PLAN_PRUNE"


def prune_unexecuted_enabled() -> bool:
    return str(os.environ.get(_PRUNE_ENV, "")).strip().lower() in ("1", "true", "on", "yes")


def _resolve_var(var: str, evidence: List[Dict[str, Any]]) -> List[Any]:
    # var is "<source>.<path>" (source = node name or instance id, path dotted
    # into the node output). Returns every observed value for that var across
    # the evidence; empty list if the source node or path is absent.
    parts = var.split(".", 1)
    source = parts[0]
    path = parts[1] if len(parts) > 1 else ""
    values: List[Any] = []
    for e in evidence:
        if not isinstance(e, dict):
            continue
        if str(e.get("node", "") or "") != source and str(e.get("id", "") or "") != source:
            continue
        out = e.get("output")
        if path:
            for seg in path.split("."):
                out = out.get(seg) if isinstance(out, dict) else None
                if out is None:
                    break
        if out is not None:
            values.append(out)
    return values


def _satisfied(cond: Dict[str, Any], values: List[Any]) -> bool:
    op = next((o for o in ("gte", "lte", "eq", "neq") if o in cond), "")
    if not op:
        return True  # no comparison to test — keep the step
    thr = cond[op]
    for v in values:
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            if op == "eq":
                if v == thr:
                    return True
            elif op == "neq":
                if v != thr:
                    return True
            continue
        if op == "gte" and v >= thr:
            return True
        if op == "lte" and v <= thr:
            return True
        if op == "eq" and v == thr:
            return True
        if op == "neq" and v != thr:
            return True
    return False


def prune_unexecuted_steps(plan: Dict[str, Any], evidence: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Drops plan steps whose `when` condition is never satisfied in the source
    # evidence (the step never ran in the trajectory the plan was compiled
    # from). Idempotent; plan without conditions is returned unchanged.
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        return plan
    kept: List[Dict[str, Any]] = []
    dropped = 0
    for s in steps:
        if not isinstance(s, dict):
            continue
        cond = s.get("when")
        if not isinstance(cond, dict) or not str(cond.get("var", "") or ""):
            kept.append(s)
            continue
        values = _resolve_var(str(cond.get("var", "") or ""), evidence)
        if not values:
            kept.append(s)  # source not observable — cannot judge, keep
            continue
        if _satisfied(cond, values):
            kept.append(s)
        else:
            dropped += 1
            logger.warning(
                "plan_prune: dropping step %s — condition %s never satisfied in evidence",
                str(s.get("node", "") or ""),
                str(cond.get("var", "") or ""),
            )
    if dropped:
        logger.info("plan_prune: removed %s unexecuted step(s), %s remain", dropped, len(kept))
        return {**plan, "steps": kept}
    return plan
