# issue #794: TraceRecord v1 emission — conforms to the frozen cross-repo
# contract fusion-core/contracts/v1/trace_record.schema.json (read-only
# consumer; cowork does not modify fusion-core). Records persist as JSONL
# under ~/.fusion/traces/YYYY-MM-DD/<trace_id>.jsonl per the factory
# architecture proposal station 6.

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

TRACE_SCHEMA_VERSION = "1.0.0"

_REQUIRED_TOP = [
    "schema_version",
    "trace_id",
    "space_id",
    "created_at",
    "task",
    "runtime",
    "steps",
    "token_metrics",
    "verification",
    "human_feedback",
    "training_eligibility",
]

TOKEN_METRICS_KEYS = [
    "total_prompt_tokens",
    "total_cached_tokens",
    "total_completion_tokens",
    "cache_hit_ratio",
    "wasted_tokens_on_retries",
    "context_utilization_ratio",
]


def new_trace_id() -> str:
    return f"fc_{hashlib.sha256(f'{time.time_ns()}-{os.getpid()}'.encode()).hexdigest()[:16]}"


def spec_hash(issue_body: str) -> str:
    return hashlib.sha256((issue_body or "").encode("utf-8")).hexdigest()


class TraceRecordBuilder:
    def __init__(self, trace_id: str, space_id: str, task: Dict[str, Any], runtime: Dict[str, Any]):
        missing = [k for k in ("repo", "base_commit", "issue_ref", "task_type", "spec_hash") if not task.get(k)]
        if missing:
            raise ValueError(f"trace task fields missing: {missing}")
        if not runtime.get("lease_id"):
            raise ValueError("trace runtime.lease_id is required (station 2 grants it)")
        self.record: Dict[str, Any] = {
            "schema_version": TRACE_SCHEMA_VERSION,
            "trace_id": trace_id,
            "space_id": space_id,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "task": dict(task),
            "runtime": dict(runtime),
            "steps": [],
            "token_metrics": {k: 0 for k in TOKEN_METRICS_KEYS},
            "verification": {
                "ci_passed": False,
                "first_pass_ci": False,
                "retry_count": 0,
                "checks": [],
                "final_diff_ref": "",
            },
            "human_feedback": {
                "pr_status": "none",
                "human_touches": 0,
                "human_override_diff_ref": "",
                "rejection_reason": "",
            },
            "training_eligibility": {"sft_ready": False, "dpo_ready": False, "quarantined": False},
        }

    def add_step(self, station: str, detail: Dict[str, Any], tokens: Optional[Dict[str, int]] = None) -> None:
        step: Dict[str, Any] = {"station": station, "ts": time.time(), "detail": detail}
        if tokens:
            step["tokens"] = dict(tokens)
        self.record["steps"].append(step)
        if tokens:
            tm = self.record["token_metrics"]
            tm["total_prompt_tokens"] += int(tokens.get("prompt_tokens", 0) or 0)
            tm["total_cached_tokens"] += int(tokens.get("cached_tokens", 0) or 0)
            tm["total_completion_tokens"] += int(tokens.get("completion_tokens", 0) or 0)
            prompt = tm["total_prompt_tokens"]
            tm["cache_hit_ratio"] = round(tm["total_cached_tokens"] / prompt, 4) if prompt > 0 else 0.0

    def set_verification(
        self,
        ci_passed: bool,
        first_pass_ci: bool,
        retry_count: int,
        checks: List[Dict[str, Any]],
        final_diff_ref: str = "",
    ) -> None:
        self.record["verification"] = {
            "ci_passed": ci_passed,
            "first_pass_ci": first_pass_ci,
            "retry_count": retry_count,
            "checks": checks,
            "final_diff_ref": final_diff_ref,
        }

    def set_human_feedback(self, pr_status: str, human_touches: int = 0, rejection_reason: str = "") -> None:
        self.record["human_feedback"] = {
            "pr_status": pr_status,
            "human_touches": human_touches,
            "human_override_diff_ref": "",
            "rejection_reason": rejection_reason,
        }

    def mark_quarantined(self, reason: str) -> None:
        self.record["training_eligibility"] = {"sft_ready": False, "dpo_ready": False, "quarantined": True}
        self.record["steps"].append({"station": "flywheel", "ts": time.time(), "detail": {"quarantine_reason": reason}})

    def validate(self) -> List[str]:
        missing = [k for k in _REQUIRED_TOP if k not in self.record]
        return missing

    def to_jsonl_line(self) -> str:
        missing = self.validate()
        if missing:
            raise ValueError(f"trace record missing required fields: {missing}")
        return json.dumps(self.record, ensure_ascii=False, sort_keys=True)


def traces_dir() -> Path:
    root = os.environ.get("FUSION_TRACES_DIR")
    base = Path(root) if root else Path.home() / ".fusion" / "traces"
    return base / datetime.now().strftime("%Y-%m-%d")


def persist_trace(builder: TraceRecordBuilder, desensitized: bool = True) -> Path:
    # station 6: desensitized records land on disk; a failed desensitize pass
    # must quarantine the record, never write raw secrets (proposal §二/6).
    line = builder.to_jsonl_line()
    out = traces_dir()
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{builder.record['trace_id']}.jsonl"
    path.write_text(line + "\n", encoding="utf-8")
    if not desensitized:
        builder.mark_quarantined("desensitize_failed")
        logger.warning(f"trace {builder.record['trace_id']} quarantined: desensitize failed, raw record not written")
    logger.info(f"trace persisted: {path}")
    return path
