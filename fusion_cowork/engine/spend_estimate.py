# issue #779: pre-run spend estimate (Cowork parity P2) — the Ask/Delegate
# confirm card shows "预计 ≈X tokens / $Y" BEFORE the run, instead of the
# post-hoc UsagePage/budget rollup (#461/#724/#744).
#
# Honest estimator: samples the engine's in-memory execution history for the
# same workflow_id (#143 step tokens aggregated per execution) and reports
# mean/range tokens plus a USD estimate via the #461 price env
# (FUSION_COWORK_SPEND_USD_PER_MTOK). No token history, no workflow_id, or no
# configured price → estimable=false with a reason — never a made-up number.
# Pure computation, no I/O; engine history only (max ~100 executions), which
# also caps the sample window honestly.

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_MAX_SAMPLES = 50


def _price_per_mtok() -> float:
    try:
        return float(os.environ.get("FUSION_COWORK_SPEND_USD_PER_MTOK", "0"))
    except ValueError:
        return 0.0


def _execution_tokens(exec: Any) -> Dict[str, int]:
    # mirrors web_api._token_rollup (#461) but over WorkflowStep objects
    tot = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for s in getattr(exec, "steps", None) or []:
        t = getattr(s, "tokens", None)
        if not isinstance(t, dict):
            continue
        for k in tot:
            try:
                tot[k] += int(t.get(k, 0) or 0)
            except (TypeError, ValueError):
                continue
    return tot


def estimate_workflow_spend(engine: Any, workflow_id: str) -> Dict[str, Any]:
    workflow_id = str(workflow_id or "")
    if not workflow_id:
        return {"estimable": False, "reason": "no_workflow_id", "samples": 0}
    if engine is None:
        return {"estimable": False, "reason": "engine_unavailable", "samples": 0, "workflow_id": workflow_id}
    try:
        history = engine.list_executions(limit=100)
    except Exception as e:
        logger.warning(f"spend estimate: execution history unavailable: {e}")
        history = []
    samples: List[int] = []
    for exec in history:
        if getattr(exec, "workflow_id", "") != workflow_id:
            continue
        tot = _execution_tokens(exec)
        if tot["total_tokens"] > 0:
            samples.append(tot["total_tokens"])
        if len(samples) >= _MAX_SAMPLES:
            break
    if not samples:
        return {
            "estimable": False,
            "reason": "no_token_history",
            "samples": len(samples),
            "workflow_id": workflow_id,
        }
    price = _price_per_mtok()
    mean_tokens = sum(samples) / len(samples)
    est: Dict[str, Any] = {
        "estimable": True,
        "workflow_id": workflow_id,
        "samples": len(samples),
        "tokens": {"mean": int(mean_tokens), "min": min(samples), "max": max(samples)},
        "spend_usd": round(mean_tokens / 1_000_000 * price, 6) if price > 0 else 0.0,
        "spend_estimable": price > 0,
    }
    if price <= 0:
        est["reason"] = "price_not_configured"
    logger.info(
        f"spend estimate workflow={workflow_id}: samples={len(samples)} mean_tokens={int(mean_tokens)} price={price}"
    )
    return est
