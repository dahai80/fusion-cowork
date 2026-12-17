# issue #808: durable operation journal + idempotent side-effect ledger for the
# factory line. Stable operation keys (order_no, station, logical_step_id),
# STEP_INTENT before the station effect and STEP_COMPLETED after, replay dedup
# by canonical request hash, visible failure on same-key/different-payload, and
# version-gated recovery (incompatible journal/runner versions raise
# RecoveryRequired instead of silently replaying against changed logic).
#
# Atomicity scope: each journal event commits in a single SQLite transaction.
# Joining the journal commit with the OrderStore projection/audit write in ONE
# transaction needs a transaction-API on OrderStore and lands as a follow-up —
# until then the runner orders the writes journal-first so a crash never loses
# the intent record (the safe direction: re-execution is visible and dedupable).

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

JOURNAL_VERSION = 1
RUNNER_VERSION = 1
STEP_INTENT = "STEP_INTENT"
STEP_COMPLETED = "STEP_COMPLETED"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS op_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT NOT NULL,
    station TEXT NOT NULL,
    logical_step_id TEXT NOT NULL,
    operation_key TEXT NOT NULL UNIQUE,
    event TEXT NOT NULL,
    event_seq INTEGER NOT NULL,
    request_hash TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '',
    ctx_delta_json TEXT NOT NULL DEFAULT '',
    result_ref TEXT NOT NULL DEFAULT '',
    journal_version INTEGER NOT NULL,
    runner_version INTEGER NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(order_no, event_seq)
);
CREATE INDEX IF NOT EXISTS idx_op_journal_order ON op_journal(order_no, event_seq);
"""


class RecoveryRequired(RuntimeError):
    pass


class DuplicateOperationKey(RuntimeError):
    pass


def _canonical_hash(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def operation_key(order_no: str, station: str, logical_step_id: str) -> str:
    return f"{order_no}|{station}|{logical_step_id}"


class OpJournal:
    def __init__(self, db_path: str, journal_version: int = JOURNAL_VERSION, runner_version: int = RUNNER_VERSION):
        self._db_path = str(db_path)
        self._journal_version = int(journal_version)
        self._runner_version = int(runner_version)
        self._db: Any = None

    async def connect(self) -> None:
        import aiosqlite

        self._db = await aiosqlite.connect(self._db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_SCHEMA)
        await self._db.commit()
        await self._check_compatible()
        logger.info(
            f"op journal connected: {self._db_path} journal_version={self._journal_version} "
            f"runner_version={self._runner_version}"
        )

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def __aenter__(self) -> OpJournal:
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    @property
    def db(self) -> Any:
        return self._db

    async def _check_compatible(self) -> None:
        async with self._db.execute(
            "SELECT MAX(journal_version) AS jv, MAX(runner_version) AS rv FROM op_journal"
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return
        for label, stored, expected in (
            ("journal_version", row["jv"], self._journal_version),
            ("runner_version", row["rv"], self._runner_version),
        ):
            if stored is not None and int(stored) != int(expected):
                logger.error(
                    f"op journal version mismatch: stored {label}={stored} expected={expected} — RECOVERY_REQUIRED"
                )
                raise RecoveryRequired(
                    f"op journal {label} mismatch: stored={stored} expected={expected} — replay against "
                    "changed logic is forbidden; recover explicitly"
                )

    async def _next_event_seq(self, order_no: str) -> int:
        async with self._db.execute(
            "SELECT COALESCE(MAX(event_seq), 0) + 1 AS s FROM op_journal WHERE order_no=?", (order_no,)
        ) as cur:
            row = await cur.fetchone()
        return int(row["s"])

    async def record_intent(
        self, order_no: str, station: str, logical_step_id: str, request_payload: Any
    ) -> Dict[str, Any]:
        key = operation_key(order_no, station, logical_step_id)
        req_hash = _canonical_hash(request_payload)
        done = await self.completed_result(key)
        if done is not None:
            if done["request_hash"] != req_hash:
                raise DuplicateOperationKey(f"operation {key} already completed with a different request payload")
            return {
                "replay": True,
                "operation_key": key,
                "result": done["result"],
                "ctx_delta": done["ctx_delta"],
                "event_seq": done["event_seq"],
            }
        async with self._db.execute(
            "SELECT request_hash FROM op_journal WHERE operation_key=? AND event=?", (key, STEP_INTENT)
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            if str(row["request_hash"]) != req_hash:
                raise DuplicateOperationKey(f"operation {key} has a pending intent with a different request payload")
            # transport retry keeps the key — idempotent re-intent, not a duplicate effect
            return {"replay": False, "operation_key": key, "event_seq": None}
        seq = await self._next_event_seq(order_no)
        await self._db.execute(
            "INSERT INTO op_journal (order_no, station, logical_step_id, operation_key, event, event_seq, "
            "request_hash, journal_version, runner_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                order_no,
                station,
                logical_step_id,
                key,
                STEP_INTENT,
                seq,
                req_hash,
                self._journal_version,
                self._runner_version,
                time.time(),
            ),
        )
        await self._db.commit()
        logger.info(f"op journal intent: key={key} seq={seq}")
        return {"replay": False, "operation_key": key, "event_seq": seq}

    async def record_completed(
        self, key: str, result: Any, ctx_delta: Optional[Dict[str, Any]] = None, result_ref: str = ""
    ) -> None:
        cur = await self._db.execute(
            "UPDATE op_journal SET event=?, result_json=?, ctx_delta_json=?, result_ref=? "
            "WHERE operation_key=? AND event=?",
            (
                STEP_COMPLETED,
                json.dumps(result, ensure_ascii=False, default=str),
                json.dumps(ctx_delta or {}, ensure_ascii=False, default=str),
                result_ref,
                key,
                STEP_INTENT,
            ),
        )
        if cur.rowcount == 0:
            await self._db.rollback()
            raise RuntimeError(f"op journal completed without intent: {key}")
        await self._db.commit()
        logger.info(f"op journal completed: key={key}")

    async def completed_result(self, key: str) -> Optional[Dict[str, Any]]:
        async with self._db.execute(
            "SELECT result_json, ctx_delta_json, request_hash, event_seq FROM op_journal "
            "WHERE operation_key=? AND event=?",
            (key, STEP_COMPLETED),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return {
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "ctx_delta": json.loads(row["ctx_delta_json"]) if row["ctx_delta_json"] else {},
            "request_hash": str(row["request_hash"]),
            "event_seq": int(row["event_seq"]),
        }

    async def count_events(self, order_no: str, event: str) -> int:
        async with self._db.execute(
            "SELECT COUNT(*) AS c FROM op_journal WHERE order_no=? AND event=?", (order_no, event)
        ) as cur:
            row = await cur.fetchone()
        return int(row["c"])

    async def replay_projection(self, order_no: str) -> List[Dict[str, Any]]:
        # deterministic projection: completed steps in event_seq order — replaying the
        # same journal always yields the same sequence
        async with self._db.execute(
            "SELECT station, logical_step_id, operation_key, result_json, ctx_delta_json, event_seq "
            "FROM op_journal WHERE order_no=? AND event=? ORDER BY event_seq",
            (order_no, STEP_COMPLETED),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "station": str(row["station"]),
                "logical_step_id": str(row["logical_step_id"]),
                "operation_key": str(row["operation_key"]),
                "result": json.loads(row["result_json"]) if row["result_json"] else None,
                "ctx_delta": json.loads(row["ctx_delta_json"]) if row["ctx_delta_json"] else {},
                "event_seq": int(row["event_seq"]),
            }
            for row in rows
        ]
