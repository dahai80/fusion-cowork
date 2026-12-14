# issue #794: quoting engine — formalizes pre-execution pricing on top of
# spend_estimate (#779). P80 anchor from the engine's token history for the
# line workflow, complexity coefficients from the demand classify verdict
# (est_price_cny band), KV-cache discount from the history cache-hit ratio.
# Deterministic: same inputs → same quote (Rule 5 — no model calls here).

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_COMPLEXITY_COEFFICIENTS = {"simple": 1.0, "standard": 1.6, "complex": 2.8}

_KV_CACHE_DISCOUNT_DEFAULT = 0.15


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def _p80(values: List[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(round(0.8 * (len(ordered) - 1)), len(ordered) - 1)
    return ordered[idx]


def _history_token_samples(engine: Any, workflow_id: str, cap: int = 50) -> List[int]:
    if engine is None:
        return []
    try:
        history = engine.list_executions(limit=100)
    except Exception as e:
        logger.warning(f"quote: execution history unavailable: {e}")
        return []
    samples: List[int] = []
    for exec in history or []:
        if getattr(exec, "workflow_id", "") != workflow_id:
            continue
        total = 0
        for s in getattr(exec, "steps", None) or []:
            t = getattr(s, "tokens", None)
            if isinstance(t, dict):
                total += int(t.get("total_tokens", 0) or 0)
        if total > 0:
            samples.append(total)
        if len(samples) >= cap:
            break
    return samples


def _history_cache_hit_ratio(engine: Any, workflow_id: str) -> float:
    if engine is None:
        return 0.0
    prompt = 0
    cached = 0
    try:
        history = engine.list_executions(limit=100)
    except Exception:
        return 0.0
    for exec in history or []:
        if getattr(exec, "workflow_id", "") != workflow_id:
            continue
        for s in getattr(exec, "steps", None) or []:
            t = getattr(s, "tokens", None)
            if isinstance(t, dict):
                prompt += int(t.get("prompt_tokens", 0) or 0)
                cached += int(t.get("cached_tokens", 0) or 0)
    return round(cached / prompt, 4) if prompt > 0 else 0.0


def quote_order(
    engine: Any,
    workflow_id: str,
    complexity: str = "standard",
    est_price_cny: int = 0,
    token_cost_cny_per_mtok: float = 0.0,
) -> Dict[str, Any]:
    complexity = str(complexity or "standard").lower()
    coeff = _COMPLEXITY_COEFFICIENTS.get(complexity)
    if coeff is None:
        raise ValueError(f"unknown complexity: {complexity!r} (expected one of {sorted(_COMPLEXITY_COEFFICIENTS)})")
    samples = _history_token_samples(engine, workflow_id)
    p80_tokens = _p80(samples)
    discount = _env_float("FUSION_FACTORY_KV_DISCOUNT", _KV_CACHE_DISCOUNT_DEFAULT)
    ratio = _history_cache_hit_ratio(engine, workflow_id)
    kv_discount = round(1.0 - min(ratio, 1.0) * discount, 4)
    anchor_price = 0.0
    if token_cost_cny_per_mtok > 0 and p80_tokens > 0:
        anchor_price = round(p80_tokens / 1_000_000 * token_cost_cny_per_mtok * coeff * kv_discount, 2)
    quote: Dict[str, Any] = {
        "workflow_id": workflow_id,
        "complexity": complexity,
        "complexity_coefficient": coeff,
        "p80_tokens": p80_tokens,
        "samples": len(samples),
        "cache_hit_ratio": ratio,
        "kv_cache_discount": kv_discount,
        "anchor_price_cny": anchor_price,
        "est_price_cny": int(est_price_cny or 0),
        "bounded": bool(est_price_cny),
        "price_cny": min(round(anchor_price) if anchor_price > 0 else int(est_price_cny or 0), int(est_price_cny or 0))
        if est_price_cny
        else round(anchor_price),
    }
    if not samples:
        quote["reason"] = "no_token_history"
    if not est_price_cny:
        quote["reason"] = quote.get("reason", "") + (";no_est_price" if quote.get("reason") else "no_est_price")
    logger.info(
        f"quote workflow={workflow_id} complexity={complexity} coeff={coeff} p80={p80_tokens} "
        f"kv_discount={kv_discount} price_cny={quote['price_cny']}"
    )
    try:
        from .dashboard import emit_quote_calibration

        emit_quote_calibration(quote)
    except Exception as e:
        logger.warning(f"quote calibration emission skipped: {e}")
    return quote
