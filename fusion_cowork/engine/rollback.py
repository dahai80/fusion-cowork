# issue #775: file-effect journal + user-triggerable rollback for the default
# local backend. #570's git-snapshot rollback only covers the fusion_executor
# backend; plain file-writing nodes (file_output, apply_edit, ...) had no undo.
#
# Contract: nodes call snapshot_before(path) BEFORE their first write/delete of
# that path. The journal records the original bytes (backup copy) + sha256 in
# SQLite (same FUSION_COWORK_WEB_DIR override as EffectJournal/ApprovalJournal).
# For files the node creates (nothing existed before), the node calls
# mark_created(path) AFTER the write so the created-hash is attached to the same
# row — rollback then removes the file only if its content still matches what
# the node wrote (never clobber user edits made after the run).
#
# rollback_execution(execution_id) restores in reverse journal order.
# Execution identity comes from the run_ids_var ContextVar the engine sets
# around node execution — helpers are no-ops outside an engine run.
# Nodes that never call snapshot are simply not rollbackable — the web/API
# surface reports that honestly (no_effects) instead of pretending.

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sqlite3
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

run_ids_var: ContextVar[Optional[Tuple[str, str]]] = ContextVar("rollback_run_ids", default=None)


def _journal_base() -> Path:
    web_dir = os.environ.get("FUSION_COWORK_WEB_DIR")
    base = Path(web_dir) if web_dir else Path.home() / ".fusion-cowork" / "web"
    return base


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class FileEffectJournal:
    def __init__(self, path: str | Path | None = None):
        self._path = Path(path) if path else _journal_base() / "file_effect_journal.db"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS file_effects ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "execution_id TEXT NOT NULL,"
            "node_id TEXT NOT NULL,"
            "path TEXT NOT NULL,"
            "op TEXT NOT NULL,"
            "before_hash TEXT NOT NULL DEFAULT '',"
            "backup_path TEXT NOT NULL DEFAULT '',"
            "created_hash TEXT NOT NULL DEFAULT '',"
            "ts REAL NOT NULL)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_file_effects_exec ON file_effects (execution_id)")
        self._conn.commit()
        logger.info("File effect journal ready: %s", self._path)

    def record(
        self,
        execution_id: str,
        node_id: str,
        path: str | Path,
        op: str,
        before_hash: str = "",
        backup_path: str = "",
        created_hash: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO file_effects (execution_id, node_id, path, op, before_hash, backup_path, created_hash, ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%s','now'))",
                (execution_id, node_id, str(path), op, before_hash, str(backup_path), created_hash),
            )
            self._conn.commit()

    def attach_created_hash(self, execution_id: str, node_id: str, path: str | Path, created_hash: str) -> None:
        # fills created_hash on the node's latest row for this path (the
        # snapshot_before row written immediately before the write)
        with self._lock:
            self._conn.execute(
                "UPDATE file_effects SET created_hash = ? WHERE id = ("
                " SELECT id FROM file_effects WHERE execution_id = ? AND node_id = ? AND path = ?"
                " ORDER BY id DESC LIMIT 1)",
                (created_hash, execution_id, node_id, str(path)),
            )
            self._conn.commit()

    def effects(self, execution_id: str) -> List[Dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, node_id, path, op, before_hash, backup_path, created_hash"
                " FROM file_effects WHERE execution_id = ? ORDER BY id",
                (execution_id,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "node_id": r[1],
                "path": r[2],
                "op": r[3],
                "before_hash": r[4],
                "backup_path": r[5],
                "created_hash": r[6],
            }
            for r in rows
        ]

    def clear(self, execution_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM file_effects WHERE execution_id = ?", (execution_id,))
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()


_journal: Optional[FileEffectJournal] = None
_journal_lock = threading.Lock()


def get_file_effect_journal() -> FileEffectJournal:
    global _journal
    with _journal_lock:
        if _journal is None:
            _journal = FileEffectJournal()
        return _journal


def snapshot_before(path: str | Path, op: str = "write", journal: Optional[FileEffectJournal] = None) -> Optional[Dict]:
    # call BEFORE writing/deleting path; no-op outside an engine run
    ids = run_ids_var.get()
    if ids is None:
        logger.debug(f"rollback snapshot skipped (no engine run context): {path}")
        return None
    execution_id, node_id = ids
    j = journal or get_file_effect_journal()
    p = Path(path).expanduser()
    if not p.exists():
        j.record(execution_id, node_id, p, op)
        return {"existed": False, "path": str(p)}
    backup_dir = _journal_base() / "files" / execution_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{node_id}-{p.name}"
    if not backup_path.exists():
        # same node touching the same path twice: keep the FIRST (oldest) backup,
        # otherwise rollback would restore an intermediate state
        shutil.copy2(p, backup_path)
    before_hash = _sha256_file(p)
    j.record(execution_id, node_id, p, op, before_hash=before_hash, backup_path=str(backup_path))
    return {"existed": True, "path": str(p), "backup": str(backup_path)}


def mark_created(path: str | Path, journal: Optional[FileEffectJournal] = None) -> None:
    # call AFTER writing a file that did not exist before the snapshot
    ids = run_ids_var.get()
    if ids is None:
        return
    p = Path(path).expanduser()
    if not p.exists():
        return
    (journal or get_file_effect_journal()).attach_created_hash(ids[0], ids[1], p, _sha256_file(p))


@dataclass
class RollbackReport:
    execution_id: str
    restored: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    skipped: List[Dict] = field(default_factory=list)
    errors: List[Dict] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "execution_id": self.execution_id,
            "restored": self.restored,
            "removed": self.removed,
            "skipped": self.skipped,
            "errors": self.errors,
        }


def rollback_execution(execution_id: str, journal: Optional[FileEffectJournal] = None) -> RollbackReport:
    j = journal or get_file_effect_journal()
    effects = j.effects(execution_id)
    report = RollbackReport(execution_id=execution_id)
    for eff in reversed(effects):
        p = Path(eff["path"]).expanduser()
        try:
            if not eff["before_hash"]:
                # pure create: remove only if content still matches what the node wrote
                if not eff["created_hash"]:
                    report.skipped.append({"path": str(p), "reason": "created without recorded hash"})
                elif p.exists() and _sha256_file(p) == eff["created_hash"]:
                    p.unlink()
                    report.removed.append(str(p))
                else:
                    report.skipped.append({"path": str(p), "reason": "created file changed since run"})
                continue
            backup = Path(eff["backup_path"]) if eff["backup_path"] else None
            if backup and backup.exists():
                shutil.copy2(backup, p)
                report.restored.append(str(p))
            else:
                report.skipped.append({"path": str(p), "reason": "no backup available"})
        except Exception as e:
            logger.error(f"rollback failed for {p}: {e}", exc_info=True)
            report.errors.append({"path": str(p), "error": str(e)})
    j.clear(execution_id)
    try:
        # per-run backup dir pruned only when empty (kept entries belong to a restore failure)
        (_journal_base() / "files" / execution_id).rmdir()
    except OSError:
        pass
    logger.info(
        f"rollback run={execution_id}: restored={len(report.restored)} removed={len(report.removed)} "
        f"skipped={len(report.skipped)} errors={len(report.errors)}"
    )
    return report
