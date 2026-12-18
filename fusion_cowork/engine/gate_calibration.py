# issue #858: RunGate calibration (follow-up to #809) — derive running/pending
# caps from real budget headroom (pre-run spend estimate #779 x configured
# budget) instead of static env defaults. Env override stays authoritative:
# FUSION_COWORK_MAX_RUNNING_RUNS / FUSION_COWORK_MAX_PENDING_RUNS set = legacy
# static behavior; absent env = calibrated value. Not estimable (no token
# history or no budget configured) = no calibration, gate keeps its static caps.

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_DEFAULT_UTILIZATION = 0.5
_DEFAULT_CEILING = 64


def calibrated_caps(
    mean_spend_usd: float, budget_usd: float, utilization: float = _DEFAULT_UTILIZATION, ceiling: int = _DEFAULT_CEILING
) -> Optional[Dict[str, Any]]:
    # headroom in runs = budget / mean cost per run; only a fraction of it may
    # run concurrently (utilization), the rest stays as burst headroom
    if mean_spend_usd <= 0 or budget_usd <= 0:
        return None
    headroom = budget_usd / mean_spend_usd
    max_running = max(1, min(int(headroom * utilization), int(ceiling)))
    return {
        "max_running": max_running,
        "max_pending": min(2 * max_running, 2 * int(ceiling)),
        "source": "calibrated",
    }


def calibration_inputs(engine: Any, price_per_mtok: float = 0.0, budget_usd: float = 0.0) -> Dict[str, Any]:
    # gather the calibration inputs from live telemetry: mean total tokens per
    # execution (engine history, same window as the #779 estimator) priced via
    # the #461 price env, and the configured budget (global BudgetTracker cap
    # or FUSION_COWORK_RUN_BUDGET_USD)
    if price_per_mtok <= 0:
        try:
            price_per_mtok = float(os.environ.get("FUSION_COWORK_SPEND_USD_PER_MTOK", "0") or 0)
        except ValueError:
            price_per_mtok = 0.0
    if budget_usd <= 0:
        try:
            budget_usd = float(os.environ.get("FUSION_COWORK_RUN_BUDGET_USD", "0") or 0)
        except ValueError:
            budget_usd = 0.0
    if budget_usd <= 0:
        try:
            from ..ai.budget import get_budget_tracker

            budget_usd = float(get_budget_tracker().max_budget_usd or 0.0)
        except Exception:
            budget_usd = 0.0
    samples = []
    try:
        history = engine.list_executions(limit=100) if engine is not None else []
    except Exception as e:
        logger.warning(f"gate calibration: execution history unavailable: {e}")
        history = []
    from .spend_estimate import _execution_tokens

    for exec in history:
        tot = _execution_tokens(exec)
        if tot["total_tokens"] > 0:
            samples.append(tot["total_tokens"])
    if not samples or price_per_mtok <= 0 or budget_usd <= 0:
        reason = "no_token_history" if not samples else ("price_not_configured" if price_per_mtok <= 0 else "no_budget")
        return {"estimable": False, "reason": reason, "samples": len(samples)}
    mean_tokens = sum(samples) / len(samples)
    mean_spend = mean_tokens / 1_000_000 * price_per_mtok
    return {
        "estimable": True,
        "samples": len(samples),
        "mean_tokens": int(mean_tokens),
        "mean_spend_usd": mean_spend,
        "budget_usd": budget_usd,
    }


def calibrate_gate(gate: Any, mean_spend_usd: float, budget_usd: float) -> Dict[str, Any]:
    # apply calibrated caps to a live gate unless a static env override wins
    if (
        os.environ.get("FUSION_COWORK_MAX_RUNNING_RUNS", "").strip()
        or os.environ.get("FUSION_COWORK_MAX_PENDING_RUNS", "").strip()
    ):
        logger.info("gate calibration skipped: static env override present (legacy caps win)")
        return {"applied": False, "reason": "env_override"}
    caps = calibrated_caps(mean_spend_usd, budget_usd)
    if caps is None:
        return {"applied": False, "reason": "not_estimable"}
    gate.apply_caps(caps["max_running"], caps["max_pending"], source="calibrated")
    logger.info(
        f"gate calibrated: max_running={caps['max_running']} max_pending={caps['max_pending']} "
        f"(budget=${budget_usd:.4f} mean_spend=${mean_spend_usd:.6f})"
    )
    return {"applied": True, **caps}
