"""Usage settlement — idempotent per-attempt token accounting for #835.

One UsageSettlement per logical inference attempt (a chat()/stream_chat()
call, surviving internal HTTP retries). Collects terminal usage frames from
the provider, deduplicates repeated cumulative samples (never sums them),
classifies the outcome as exact / incomplete / unknown, and settles into
TokenBudgetGuard.record_usage exactly once per attempt.

Exact reconciliation of aborted local MLX generation additionally depends
on fusion-mlx #1985; until then aborted usage stays explicitly incomplete.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

STATUS_EXACT = "exact"
STATUS_INCOMPLETE = "incomplete"
STATUS_UNKNOWN = "unknown"


@dataclass
class StreamOutcome:
    """Terminal accounting outcome for one logical inference attempt."""

    status: str = STATUS_UNKNOWN
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "reason": self.reason,
        }


def _valid_token_count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


@dataclass
class UsageSettlement:
    """Collects usage frames for one logical attempt; settles exactly once."""

    _frames: List[dict] = field(default_factory=list)
    _done: bool = False
    _failure_reason: str = ""
    _settled: bool = False

    def accept_usage(self, usage: Any) -> bool:
        """Record one usage frame. Repeated cumulative samples replace the
        stored frame (last wins, never summed). Invalid frames are rejected.
        Returns True when the frame was accepted."""
        if self._done:
            logger.warning("usage frame after stream end ignored (attempt already closed)")
            return False
        if not isinstance(usage, dict):
            logger.warning("malformed usage frame rejected: %r", type(usage).__name__)
            return False
        prompt = _valid_token_count(usage.get("prompt_tokens"))
        completion = _valid_token_count(usage.get("completion_tokens"))
        if prompt is None or completion is None:
            logger.warning("usage frame without valid prompt/completion tokens rejected")
            return False
        cached = (
            usage.get("prompt_tokens_details", {}).get("cached_tokens")
            if isinstance(usage.get("prompt_tokens_details"), dict)
            else None
        )
        cached = _valid_token_count(cached) or 0
        if self._frames:
            last = self._frames[-1]
            if last.get("prompt_tokens") == (prompt or 0) and last.get("completion_tokens") == (completion or 0):
                logger.debug("duplicate usage frame ignored (identical to previous)")
                return False
        self._frames.append(
            {
                "prompt_tokens": prompt or 0,
                "completion_tokens": completion or 0,
                "cached_tokens": cached,
            }
        )
        return True

    def frame_count(self) -> int:
        return len(self._frames)

    def truncate_to(self, count: int) -> None:
        """Drop frames collected by a failed HTTP attempt before retrying —
        partial usage from a broken stream must not merge into the retry's
        accounting (reconnects cannot double-charge)."""
        del self._frames[count:]

    def mark_done(self) -> None:
        """Stream completed normally (terminal [DONE] seen)."""
        self._done = True

    def mark_incomplete(self, reason: str) -> None:
        """Stream broke mid-flight (disconnect, malformed stream, no terminal).
        Never settles as exact."""
        self._done = True
        self._failure_reason = reason
        logger.warning("stream marked incomplete: %s", reason)

    def outcome(self) -> StreamOutcome:
        if self._failure_reason:
            return StreamOutcome(
                status=STATUS_INCOMPLETE,
                reason=self._failure_reason,
            )
        if not self._frames:
            return StreamOutcome(status=STATUS_UNKNOWN, reason="no usage frame received")
        last = self._frames[-1]
        if not self._done:
            return StreamOutcome(
                status=STATUS_UNKNOWN,
                reason="usage received but stream did not complete",
            )
        if len(self._frames) > 1:
            logger.info(
                "settlement merged %d cumulative usage frames, using last (no summing)",
                len(self._frames),
            )
        return StreamOutcome(
            status=STATUS_EXACT,
            prompt_tokens=last["prompt_tokens"],
            completion_tokens=last["completion_tokens"],
            cached_tokens=last["cached_tokens"],
        )

    def settle(self, ctx: Any) -> StreamOutcome:
        """Settle into TokenBudgetGuard.record_usage exactly once per attempt.
        Only exact outcomes charge the ctx; incomplete/unknown outcomes are
        logged and returned without touching consumed_tokens."""
        from ..runtime_controls import TokenBudgetGuard

        if self._settled:
            logger.warning("settle() called twice for one attempt — ignoring (no double charge)")
            return self.outcome()
        result = self.outcome()
        self._settled = True
        if result.status != STATUS_EXACT:
            logger.warning(
                "attempt settled %s (reason=%s) — no exact usage charged to ctx",
                result.status,
                result.reason,
            )
            return result
        TokenBudgetGuard.record_usage(ctx, result.prompt_tokens, result.completion_tokens)
        logger.info(
            "usage settled: +%d/+%d (ctx consumed=%s)",
            result.prompt_tokens,
            result.completion_tokens,
            getattr(ctx, "consumed_tokens", "?"),
        )
        return result
