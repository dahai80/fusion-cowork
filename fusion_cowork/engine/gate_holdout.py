# issue #858: holdout promotion — replay a holdout set of historical run
# receipts against the calibrated admission caps and compare admit/reject
# decisions with observed outcomes. A receipt is {key, terminal_class,
# started_at, finished_at} (arrival order irrelevant — replay sorts by
# started_at). Legacy baseline = no gate (every run admitted). A regression is
# a receipt the calibrated caps would reject whose historical outcome was
# delivered_ok — promotion is allowed only when regressions == 0.

from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def replay_holdout(records: List[Dict[str, Any]], max_running: int, max_pending: int = 0) -> Dict[str, Any]:
    ordered = sorted(
        (r for r in records or [] if _receipt_ok(r)),
        key=lambda r: (float(r.get("started_at") or 0.0), float(r.get("finished_at") or 0.0)),
    )
    running: List[float] = []  # finish times of in-flight admitted runs
    pending: List[float] = []
    admitted = 0
    rejected = 0
    pended = 0
    regressions = 0
    calibrated_completed = 0
    legacy_completed = 0
    for record in ordered:
        finished = float(record.get("finished_at") or 0.0)
        started = float(record.get("started_at") or 0.0)
        delivered = str(record.get("terminal_class") or "") == "delivered_ok"
        if delivered:
            legacy_completed += 1
        # retire finished work before this arrival
        running = [f for f in running if f > started]
        pending = [f for f in pending if f > started]
        if len(running) < max(0, int(max_running)):
            running.append(finished)
            admitted += 1
        elif max_pending > 0 and len(pending) < int(max_pending):
            # queued (not rejected) — its completion is delayed, never lost
            pending.append(finished)
            pended += 1
        else:
            rejected += 1
            if delivered:
                regressions += 1
    # completed-run rate comparison: legacy counts every delivered receipt; the
    # calibrated projection counts delivered receipts minus rejected ones
    calibrated_completed = legacy_completed - regressions
    report = {
        "total_receipts": len(ordered),
        "max_running": int(max_running),
        "max_pending": int(max_pending),
        "admitted": admitted,
        "pended": pended,
        "rejected": rejected,
        "legacy_completed": legacy_completed,
        "calibrated_completed": calibrated_completed,
        "regressions": regressions,
        "promote": regressions == 0,
    }
    logger.info(
        f"gate holdout replay: receipts={report['total_receipts']} admitted={admitted} pended={pended} "
        f"rejected={rejected} regressions={regressions} promote={report['promote']}"
    )
    return report


def _receipt_ok(record: Dict[str, Any]) -> bool:
    try:
        float(record.get("started_at"))
        float(record.get("finished_at"))
    except (TypeError, ValueError):
        return False
    return bool(str(record.get("terminal_class") or "").strip())
