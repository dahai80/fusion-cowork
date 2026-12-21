"""Effect receipt journal — per-side-effect idempotency for resumed nodes.

Gap (recovery-bench Arm A): engine resume skips completed steps per node, not per
side effect. A node interrupted between two external effects re-executes the
effects it already committed. Nodes opt in by guarding each external effect with
BaseNode.effect_pending/effect_committed; the journal records receipts in SQLite
so a resumed process skips them.

Crash window: a crash between the effect itself and effect_committed() still
duplicates that one effect on resume — the receipt is written after the effect,
never before, so a recorded receipt always implies a committed effect.

Executor version stamp (issue #816): receipts carry an optional executor_version
column. When a resumed run provides a version, only receipts committed by the
same version are skipped; unversioned receipts (legacy) match any version.
This prevents a hot-patched executor from skipping effects committed by stale
logic.
"""

import logging
import os
import sqlite3
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

effect_receipts_var: ContextVar[Optional["EffectReceipts"]] = ContextVar("effect_receipts", default=None)


def current_effect_receipts() -> Optional["EffectReceipts"]:
    return effect_receipts_var.get()


class EffectJournal:
    def __init__(self, path: str | Path | None = None):
        # Default path honors FUSION_COWORK_WEB_DIR (same override as ApprovalJournal)
        # so test suites and sandboxed deployments redirect the web state dir
        if path:
            self._path = Path(path)
        else:
            web_dir = os.environ.get("FUSION_COWORK_WEB_DIR")
            base = Path(web_dir) if web_dir else Path.home() / ".fusion-cowork" / "web"
            self._path = base / "effect_journal.db"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS effect_receipts ("
            "execution_id TEXT NOT NULL,"
            "node_id TEXT NOT NULL,"
            "effect_key TEXT NOT NULL,"
            "ts REAL NOT NULL,"
            "executor_version TEXT,"
            "PRIMARY KEY (execution_id, node_id, effect_key))"
        )
        # issue #816: add executor_version column to existing tables (idempotent ALTER)
        try:
            self._conn.execute("ALTER TABLE effect_receipts ADD COLUMN executor_version TEXT")
            self._conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
        self._conn.commit()
        logger.info("Effect journal ready: %s", self._path)

    def committed(
        self, execution_id: str, node_id: str, effect_key: str, executor_version: Optional[str] = None
    ) -> bool:
        # issue #816: when a version is provided, only receipts from the same version
        # are considered committed; unversioned receipts (legacy) match any version
        with self._lock:
            if executor_version is not None:
                row = self._conn.execute(
                    "SELECT executor_version FROM effect_receipts WHERE execution_id = ? AND node_id = ? AND effect_key = ?",
                    (execution_id, node_id, effect_key),
                ).fetchone()
                if row is None:
                    return False
                stored_version = row[0]
                # unversioned receipts match any version (legacy behavior)
                return stored_version is None or stored_version == executor_version
            row = self._conn.execute(
                "SELECT 1 FROM effect_receipts WHERE execution_id = ? AND node_id = ? AND effect_key = ?",
                (execution_id, node_id, effect_key),
            ).fetchone()
            return row is not None

    def commit(self, execution_id: str, node_id: str, effect_key: str, executor_version: Optional[str] = None) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO effect_receipts (execution_id, node_id, effect_key, ts, executor_version)"
                " VALUES (?, ?, ?, strftime('%s','now'), ?)",
                (execution_id, node_id, effect_key, executor_version),
            )
            self._conn.commit()
            committed = cur.rowcount > 0
        if committed:
            logger.info(
                "Effect receipt committed: run=%s node=%s key=%s version=%s",
                execution_id,
                node_id,
                effect_key,
                executor_version,
            )
        return committed

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                logger.debug("Effect journal closed")


class EffectReceipts:
    """Per-execution view bound to one node; tasks read it through the ContextVar."""

    def __init__(self, journal: EffectJournal, execution_id: str, node_id: str, executor_version: Optional[str] = None):
        self._journal = journal
        self._execution_id = execution_id
        self._node_id = node_id
        self.executor_version = executor_version

    def pending(self, effect_key: str) -> bool:
        return not self._journal.committed(self._execution_id, self._node_id, effect_key, self.executor_version)

    def commit(self, effect_key: str) -> None:
        self._journal.commit(self._execution_id, self._node_id, effect_key, self.executor_version)
