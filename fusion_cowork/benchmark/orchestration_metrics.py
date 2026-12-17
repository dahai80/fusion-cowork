# issue #828: workflow-orchestration capability evaluation axis (v1).
# Telemetry-derived per-workflow metrics from existing run records —
# steps-to-goal, retry fan-out, gate-pass latency, terminal-class
# distribution (degradation-path correctness proxy). No new runner;
# surfaced at GET /api/metrics/orchestration for weekly eval reports.

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_GATE_HINTS = ("gate",)


def compute_metrics(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    by_wf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    total = 0
    for record in records or []:
        wf_id = str(record.get("workflow_id") or record.get("workflow_name") or "unknown")
        by_wf[wf_id].append(record)
        total += 1
    workflows = {wf_id: _workflow_metrics(wf_id, recs) for wf_id, recs in by_wf.items()}
    return {"workflows": workflows, "total_runs": total}


def _workflow_metrics(wf_id: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    terminal: dict[str, int] = defaultdict(int)
    delivered = 0
    steps_counts: list[float] = []
    retry_counts: list[float] = []
    gate_latencies: list[float] = []
    for record in records:
        tc = str(record.get("terminal_class") or "")
        if tc:
            terminal[tc] += 1
            if tc == "delivered_ok":
                delivered += 1
        steps = record.get("steps") or []
        retries = sum(max(int(step.get("attempt") or 1) - 1, 0) for step in steps)
        if tc == "delivered_ok":
            steps_counts.append(float(len(steps)))
        # retry fan-out = extra attempts per executed step (0.0 when no steps)
        retry_counts.append(float(retries) / len(steps) if steps else 0.0)
        for step in steps:
            name = str(step.get("node_name") or "")
            if any(hint in name for hint in _GATE_HINTS):
                gate_latencies.append(float(step.get("execution_time") or 0.0))
    metrics = {
        "runs": len(records),
        "steps_to_goal_mean": _mean(steps_counts),
        "retry_fanout_mean": _mean(retry_counts),
        "gate_pass_latency_mean": _mean(gate_latencies) if gate_latencies else None,
        "terminal_class": dict(terminal),
        "delivered_rate": delivered / len(records) if records else 0.0,
    }
    logger.info(
        f"orchestration metrics: workflow={wf_id} runs={metrics['runs']} "
        f"steps_to_goal={metrics['steps_to_goal_mean']} retry_fanout={metrics['retry_fanout_mean']} "
        f"delivered_rate={metrics['delivered_rate']}"
    )
    return metrics


def _mean(values: list[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)
