# issue #191: run-control state persistence — paused/resumed/directives/step snapshots persisted to SQLite.
# After a daemon restart (kill -9 included) RunRegistry.recover_persisted() takes the single recovery path:
# step progress (resume_steps) and control state (paused/directives) are restored together, never silently lost.
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("fusion_cowork.run_persistence")

# Forward-compatibility gate: a DB with a newer version errors out loudly (loud), never runs silently with an unrecognized format
# v2 (issue #223): +space_id column — run belongs to a workspace (Space), home page filters by directory
# v3 (issue #388): +source/labels columns (attribution persistence) + run_summaries terminal summary table
#   (GET /api/runs/{id} still queryable after daemon restart; 90-day retention)
# v5 (issue #726): +workflow_def column on run_summaries — terminal runs stay retryable
#   (stage retry / rewind) after a daemon restart via lazy hydration from the summary row
# v6 (stop-rule persistence): +budget column on run_states — the BudgetTracker snapshot
#   (cap + spent) rides the run row so a resumed run keeps its original stop-rule progress
# v7 (issue #751): +attribution column on run_summaries — the deterministic attribution
#   record (attribution/v1, issue #737) persists with the terminal summary so the failure
#   signal survives a daemon restart and stays routable (list digest + work-item intake)
# v8 (issue #823): +trace_id on active and terminal run rows — site/deck correlation survives restart
SCHEMA_VERSION = 8

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS run_states (
    run_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL DEFAULT '',
    workflow_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    paused_reason TEXT NOT NULL DEFAULT '',
    workflow_def TEXT NOT NULL DEFAULT '{}',
    steps TEXT NOT NULL DEFAULT '[]',
    directives TEXT NOT NULL DEFAULT '[]',
    memory INTEGER NOT NULL DEFAULT 1,
    space_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    labels TEXT NOT NULL DEFAULT '{}',
    trace_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS run_summaries (
    run_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL DEFAULT '',
    workflow_name TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    labels TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT '',
    error TEXT,
    steps TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL DEFAULT 0,
    started_at REAL NOT NULL DEFAULT 0,
    finished_at REAL NOT NULL DEFAULT 0,
    space_id TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    attribution TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_run_summaries_finished ON run_summaries(finished_at);
"""

# Only these two statuses are recovered — terminal rows are deleted by the registry when a run ends; leftover terminal rows are treated as dirty data and cleaned too
_ACTIVE_STATUSES = ("running", "paused")


class RunStateStore:
    # SQLite run-state store — schema creation/migrations/CRUD; callers invoke synchronously on the asyncio single thread
    def __init__(self, path: Optional[Path] = None):
        # Default path honors FUSION_COWORK_WEB_DIR (same override as
        # ApprovalJournal) so tests never read a real machine's recovered-run
        # state; unset = legacy ~/.fusion-cowork/web.
        if path:
            self._path = Path(path)
        else:
            web_dir = os.environ.get("FUSION_COWORK_WEB_DIR")
            base = Path(web_dir) if web_dir else Path.home() / ".fusion-cowork" / "web"
            self._path = base / "run_states.db"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"运行状态库 {self._path} schema v{version} 高于本版本支持的 v{SCHEMA_VERSION} — "  # i18n: user-facing
                f"请升级 fusion-cowork 后再启动 (拒绝静默降级读取)"  # i18n: user-facing
            )
        self._conn.executescript(_SCHEMA_SQL)
        if version < 2:
            # issue #223: v1 DB column backfill — idempotent ALTER (ignores OperationalError when the column exists)
            try:
                self._conn.execute("ALTER TABLE run_states ADD COLUMN space_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
        if version < 3:
            # issue #388: v2 DB backfill of source/labels columns — idempotent ALTER
            for col in ("source TEXT NOT NULL DEFAULT ''", "labels TEXT NOT NULL DEFAULT '{}'"):
                try:
                    self._conn.execute(f"ALTER TABLE run_states ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
        if version < 4:
            # issue #399: v3 DB backfill of run_summaries space_id column — idempotent ALTER
            try:
                self._conn.execute("ALTER TABLE run_summaries ADD COLUMN space_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
        if version < 5:
            # issue #726: v4 DB backfill of run_summaries workflow_def column — idempotent ALTER
            try:
                self._conn.execute("ALTER TABLE run_summaries ADD COLUMN workflow_def TEXT NOT NULL DEFAULT '{}'")
            except sqlite3.OperationalError:
                pass
        if version < 6:
            # stop-rule persistence: v5 DB backfill of run_states budget column — idempotent ALTER
            try:
                self._conn.execute("ALTER TABLE run_states ADD COLUMN budget TEXT NOT NULL DEFAULT '{}'")
            except sqlite3.OperationalError:
                pass
        if version < 7:
            # issue #751: v6 DB backfill of run_summaries attribution column — idempotent ALTER
            try:
                self._conn.execute("ALTER TABLE run_summaries ADD COLUMN attribution TEXT NOT NULL DEFAULT '{}'")
            except sqlite3.OperationalError:
                pass
        if version < 8:
            # issue #823: preserve site/deck trace correlation across active-run recovery and terminal lookup
            for table in ("run_states", "run_summaries"):
                try:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN trace_id TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    pass
        if version < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.commit()
        logger.info(f"Run-state store ready: {self._path} (schema v{SCHEMA_VERSION})")

    def save(
        self,
        record: Dict[str, Any],
        paused_reason: str = "",
    ) -> None:
        # upsert the full row — record is owned by RunRegistry (includes workflow_def/steps/directives)
        run_id = str(record.get("run_id", ""))
        if not run_id:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO run_states
                    (run_id, workflow_id, workflow_name, status, paused_reason, workflow_def,
                     steps, directives, memory, space_id, source, labels, budget, trace_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    str(record.get("workflow_id", "")),
                    str(record.get("workflow_name", "")),
                    str(record.get("status", "running")),
                    paused_reason,
                    json.dumps(record.get("workflow_def") or {}, ensure_ascii=False),
                    json.dumps(record.get("steps") or [], ensure_ascii=False),
                    json.dumps(record.get("directives") or [], ensure_ascii=False),
                    1 if record.get("memory", True) else 0,
                    str(record.get("space_id") or ""),
                    str(record.get("source") or ""),
                    json.dumps(record.get("labels") or {}, ensure_ascii=False),
                    json.dumps(record.get("budget") or {}, ensure_ascii=False),
                    str(record.get("trace_id") or ""),
                    float(record.get("created_at") or time.time()),
                    time.time(),
                ),
            )
            self._conn.commit()

    def delete(self, run_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM run_states WHERE run_id = ?", (run_id,))
            self._conn.commit()

    def load_active(self) -> List[Dict[str, Any]]:
        # Return running/paused rows (dicts); leftover terminal rows are cleaned and WARNed (loud, not silent)
        rows: List[Dict[str, Any]] = []
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM run_states WHERE status IN (?, ?) ORDER BY created_at",
                _ACTIVE_STATUSES,
            )
            rows = [dict(r) for r in cur.fetchall()]
            cur = self._conn.execute("SELECT run_id, status FROM run_states")
            stale = [r["run_id"] for r in cur.fetchall() if r["status"] not in _ACTIVE_STATUSES]
            if stale:
                logger.warning(f"Run-state store contains {len(stale)} leftover terminal rows, cleaned: {stale}")
                self._conn.executemany("DELETE FROM run_states WHERE run_id = ?", [(r,) for r in stale])
                self._conn.commit()
        return rows

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM run_states").fetchone()[0])

    # -------------------------------------------------- terminal summaries (issue #388)

    @staticmethod
    def _deck_summary_projection(output: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        raw_state = output.get("deck_state")
        if not isinstance(raw_state, dict) or not raw_state.get("job_id"):
            return None
        # #943: terminal deck states contain the full AST and research corpus,
        # but site reconciliation still needs the canonical phase and artifact
        # pointer. Keep a valid lightweight state rather than dropping all output.
        state = {
            key: value
            for key, value in raw_state.items()
            if key
            not in {
                "deck_schema",
                "research_dossier",
                "research_gap_queries",
                "current_ast",
                "slide_manifest",
                "last_diagnostics",
                "pending_previews",
                "visual_defects",
                "slide_patch_history",
                "pending_l1_instructions",
                "source_corpus",
                "verification",
            }
        }
        best = state.get("best_revision")
        if isinstance(best, dict):
            state["best_revision"] = {
                key: value for key, value in best.items() if key not in {"ast", "diagnostics_snapshot"}
            }
        projected = {key: value for key, value in output.items() if key != "deck_state"}
        projected["deck_state"] = state
        return projected

    @staticmethod
    def _summary_steps(steps: Any) -> List[Dict[str, Any]]:
        # per-step summary: attribution/billing needs node identity + status + duration;
        # issue #726: output_data is now kept (capped per step) so a hydrated terminal run
        # can replay upstream outputs on stage retry — steps whose output exceeded the cap
        # are flagged output_truncated and re-executed instead of replayed with empty inputs
        out: List[Dict[str, Any]] = []
        for s in steps or []:
            if not isinstance(s, dict):
                continue
            output = s.get("output_data")
            truncated = False
            if isinstance(output, dict) and output:
                try:
                    if len(json.dumps(output, ensure_ascii=False, default=str)) > 16384:
                        projected = RunStateStore._deck_summary_projection(output)
                        if (
                            projected is not None
                            and len(json.dumps(projected, ensure_ascii=False, default=str)) <= 16384
                        ):
                            output = projected
                        else:
                            output = {}
                        truncated = True
                except (TypeError, ValueError):
                    output, truncated = {}, True
            else:
                output = {}
            entry: Dict[str, Any] = {
                "node_id": str(s.get("node_id", "")),
                "node_name": str(s.get("node_name", "")),
                "status": str(s.get("status", "")),
                "execution_time": s.get("execution_time"),
                "attempt": s.get("attempt"),
                # issue #726: keep the error text (truncated) so post-restart stage retry
                # surfaces previous_error instead of an empty string
                "error": str(s.get("error") or "")[:500],
                "output_data": output if isinstance(output, dict) else {},
            }
            if truncated:
                entry["output_truncated"] = True
            out.append(entry)
        return out

    def save_summary(self, record: Dict[str, Any]) -> None:
        # Terminal summary upsert — called by RunRegistry when a run ends (replaces direct delete);
        # keeps source/labels + per-step durations for downstream (fusion-commerce) reconciliation/crash recovery
        run_id = str(record.get("run_id", ""))
        if not run_id:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO run_summaries
                    (run_id, workflow_id, workflow_name, source, labels, status, error,
                     steps, created_at, started_at, finished_at, space_id, workflow_def, attribution, trace_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    str(record.get("workflow_id", "")),
                    str(record.get("workflow_name", "")),
                    str(record.get("source") or ""),
                    json.dumps(record.get("labels") or {}, ensure_ascii=False),
                    str(record.get("status") or ""),
                    record.get("error"),
                    json.dumps(self._summary_steps(record.get("steps")), ensure_ascii=False),
                    float(record.get("created_at") or 0.0),
                    float(record.get("started_at") or 0.0),
                    float(record.get("finished_at") or time.time()),
                    str(record.get("space_id") or ""),
                    json.dumps(record.get("workflow_def") or {}, ensure_ascii=False),
                    json.dumps(record.get("attribution_record") or {}, ensure_ascii=False),
                    str(record.get("trace_id") or ""),
                ),
            )
            self._conn.commit()

    def load_summary(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM run_summaries WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["labels"] = json.loads(d.get("labels") or "{}")
        except (TypeError, ValueError):
            d["labels"] = {}
        try:
            d["steps"] = json.loads(d.get("steps") or "[]")
        except (TypeError, ValueError):
            d["steps"] = []
        try:
            d["workflow_def"] = json.loads(d.get("workflow_def") or "{}")
        except (TypeError, ValueError):
            d["workflow_def"] = {}
        try:
            d["attribution_record"] = json.loads(d.get("attribution") or "{}")
        except (TypeError, ValueError):
            d["attribution_record"] = {}
        return d

    def load_summaries(self, limit: int = 100) -> List[Dict[str, Any]]:
        # Recent terminal summaries (finished_at DESC); deserializes labels/steps like load_summary
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM run_summaries ORDER BY finished_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            try:
                d["labels"] = json.loads(d.get("labels") or "{}")
            except (TypeError, ValueError):
                d["labels"] = {}
            try:
                d["steps"] = json.loads(d.get("steps") or "[]")
            except (TypeError, ValueError):
                d["steps"] = []
            try:
                d["workflow_def"] = json.loads(d.get("workflow_def") or "{}")
            except (TypeError, ValueError):
                d["workflow_def"] = {}
            out.append(d)
        return out

    def prune_summaries(self, retention_days: int = 90) -> int:
        # Retention cleanup — deletes terminal summaries older than the default 90 days; returns deleted row count
        cutoff = time.time() - max(0, int(retention_days)) * 86400
        with self._lock:
            cur = self._conn.execute("DELETE FROM run_summaries WHERE finished_at < ?", (cutoff,))
            self._conn.commit()
        if cur.rowcount:
            logger.info(
                f"Terminal summary retention cleanup: deleted {cur.rowcount} rows (retention={retention_days}d)"
            )
        return int(cur.rowcount)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
