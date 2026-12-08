# issue #738: task-efficiency integration — requirement-level work items spanning
# runs, with acceptance write-back. A requirement/delivery order is the parent
# work item; multiple run_ids hang under it. Stage retries stay inside one run
# (distinguished by node_id/attempt). Bill totals are ESTIMATES — per-node
# amounts and estimates are never presented as paid cost; the only recorded
# outcome is the explicit acceptance write-back (approved / release_gate /
# customer_accepted). A green PR/pipeline is evidence only.

import json
import logging
import secrets
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ACCEPTANCE_OUTCOMES = ("approved", "release_gate", "customer_accepted")


def _now() -> float:
    return time.time()


class WorkItemStore:
    """JSON-file-backed work item registry (atomic write, single-process)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._items: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._items = {k: v for k, v in raw.items() if isinstance(v, dict)}
        except Exception as e:
            logger.warning(f"work item store load failed (starting empty): {e}")
            self._items = {}

    def _save_locked(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def create(
        self,
        title: str,
        source: str = "",
        run_ids: Optional[List[str]] = None,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        wid = f"WI-{secrets.token_hex(4)}"
        item = {
            "work_item_id": wid,
            "title": title,
            "source": source or "",
            "status": "open",
            "runs": list(run_ids or []),
            "evidence": evidence or None,
            "acceptance": None,
            "created_at": _now(),
            "updated_at": _now(),
        }
        with self._lock:
            self._items[wid] = item
            self._save_locked()
        logger.info(f"[work-items] created {wid}: {title} runs={item['runs']}")
        return dict(item)

    def get(self, work_item_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._items.get(work_item_id)
            return dict(item) if item else None

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return sorted(
                (dict(v) for v in self._items.values()),
                key=lambda i: i.get("created_at", 0.0),
                reverse=True,
            )

    def attach_run(self, work_item_id: str, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._items.get(work_item_id)
            if item is None:
                return None
            if run_id not in item["runs"]:
                item["runs"].append(run_id)
                item["updated_at"] = _now()
                self._save_locked()
                logger.info(f"[work-items] {work_item_id} attached run {run_id}")
            return dict(item)

    def record_acceptance(
        self, work_item_id: str, outcome: str, evidence: str = "", accepted_by: str = ""
    ) -> Optional[Dict[str, Any]]:
        if outcome not in ACCEPTANCE_OUTCOMES:
            return None
        with self._lock:
            item = self._items.get(work_item_id)
            if item is None:
                return None
            item["acceptance"] = {
                "outcome": outcome,
                "evidence": evidence or "",
                "accepted_by": accepted_by or "",
                "accepted_at": datetime.now(UTC).isoformat(),
            }
            item["status"] = "accepted"
            item["updated_at"] = _now()
            self._save_locked()
            logger.info(f"[work-items] {work_item_id} acceptance recorded: {outcome}")
            return dict(item)


def build_bill(item: Dict[str, Any], run_records: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Deterministic bill for a work item from its runs' step receipts.

    Rows are per (run, node_id, attempt) — stage retries stay inside one run and
    are distinguished by attempt. All attempts are summed (rework included);
    failed runs stay in the ledger. Totals are estimates, never paid cost.
    """
    rows: List[Dict[str, Any]] = []
    total_tokens = 0
    total_spend_estimate = 0.0
    attempts = 0
    failed_runs = 0
    for run_id in item.get("runs", []):
        record = run_records.get(run_id)
        if record is None:
            rows.append(
                {
                    "run_id": run_id,
                    "node_id": "",
                    "stage": "",
                    "attempt": 0,
                    "tokens": 0,
                    "spend_estimate": 0.0,
                    "status": "missing",
                }
            )
            continue
        if str(record.get("status", "")) == "failed":
            failed_runs += 1
        per_attempt: Dict[tuple, Dict[str, Any]] = {}
        for s in record.get("steps") or []:
            if not isinstance(s, dict):
                continue
            node_id = str(s.get("node_id") or "")
            attempt = int(s.get("attempt") or 1)
            key = (node_id, attempt)
            tokens = 0
            t = s.get("tokens")
            if isinstance(t, dict):
                try:
                    tokens = int(t.get("total_tokens", 0) or 0)
                except (TypeError, ValueError):
                    tokens = 0
            row = per_attempt.get(key)
            if row is None:
                row = {
                    "run_id": run_id,
                    "node_id": node_id,
                    "stage": str(s.get("node_display_name") or s.get("node_name") or node_id),
                    "attempt": attempt,
                    "tokens": 0,
                    "spend_estimate": 0.0,
                    "status": str(s.get("status") or ""),
                }
                per_attempt[key] = row
            row["tokens"] += tokens
            out = s.get("output_data")
            if isinstance(out, dict):
                try:
                    row["spend_estimate"] += float(out.get("spend_usd", 0) or 0)
                except (TypeError, ValueError):
                    pass
            if str(s.get("status")) == "failed":
                row["status"] = "failed"
        # rows stay in step-execution order (insertion order of per_attempt)
        for row in per_attempt.values():
            rows.append(row)
            total_tokens += row["tokens"]
            total_spend_estimate += row["spend_estimate"]
            attempts += 1
    acceptance = item.get("acceptance")
    return {
        "schema": "work-item-bill/v1",
        "work_item_id": item.get("work_item_id", ""),
        "rows": rows,
        "totals": {
            "attempts": attempts,
            "total_tokens": total_tokens,
            # issue #738: estimates are never paid cost — explicit marker on the bill
            "spend_estimate": round(total_spend_estimate, 6),
            "amounts_are_estimates": True,
            "paid": bool(acceptance),
            "failed_runs_retained": failed_runs,
        },
        "acceptance": acceptance,
    }
