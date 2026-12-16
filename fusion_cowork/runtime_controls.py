"""Runtime controls — TokenBudgetGuard hard-cutoff + LeaseRecoveryScheduler.

Issue #803: P0 budget enforcement and crash recovery for the factory pipeline.

TokenBudgetGuard intercepts inference calls with pre/post token accounting,
raising TokenBudgetExceededError on breach and transitioning the run to FAILED.

LeaseRecoveryScheduler handles lease revocation (PAUSED_BY_LEASE) and FIFO
resume of paused runs with quota exhaustion and missing-worktree guards.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Protocol

logger = logging.getLogger(__name__)


class TokenBudgetExceededError(RuntimeError):
    """Raised when consumed tokens breach max_token_budget."""


@dataclass
class BudgetAlert:
    """Structured alert emitted when the token budget is breached."""

    order_id: str
    quote_id: str
    consumed_tokens: int
    max_token_budget: int
    stage: str
    triggered_at: float


class LeaseClientProtocol(Protocol):
    """Minimal lease client interface for factory sandbox lifecycle."""

    def is_factory_mode_ready(self) -> bool: ...

    def acquire_sandbox(self, order_id: str, budget_mb: int) -> Optional[str]: ...

    def release(self, lease_id: str) -> None: ...


class ContextStoreProtocol(Protocol):
    """Minimal context store interface for run persistence."""

    def save(self, ctx: Any) -> None: ...

    def list_by_state(self, state: str) -> List[Any]: ...


class TokenBudgetGuard:
    """Token budget hard-cutoff interceptor for inference calls."""

    @staticmethod
    def check_before_call(ctx: Any) -> None:
        """Pre-inference check: raise if consumed_tokens >= max_token_budget."""
        consumed = getattr(ctx, "consumed_tokens", 0)
        max_budget = getattr(ctx, "max_token_budget", 0)
        if max_budget > 0 and consumed >= max_budget:
            raise TokenBudgetExceededError(f"Token budget exhausted: {consumed}/{max_budget} tokens consumed")

    @staticmethod
    def record_usage(ctx: Any, prompt_tokens: int, completion_tokens: int) -> None:
        """Post-inference accounting: accumulate tokens, raise on breach."""
        ctx.consumed_tokens = getattr(ctx, "consumed_tokens", 0) + prompt_tokens + completion_tokens
        max_budget = getattr(ctx, "max_token_budget", 0)
        if max_budget > 0 and ctx.consumed_tokens >= max_budget:
            raise TokenBudgetExceededError(
                f"Token budget exhausted: {ctx.consumed_tokens}/{max_budget} tokens consumed"
            )

    @staticmethod
    def abort_on_breach(
        ctx: Any,
        lease_client: LeaseClientProtocol,
        store: ContextStoreProtocol,
    ) -> BudgetAlert:
        """Release lease, transition to FAILED, persist, return BudgetAlert."""
        lease_id = getattr(ctx, "lease_id", None)
        if lease_id and lease_client:
            try:
                lease_client.release(lease_id)
            except Exception as exc:
                logger.warning("lease release failed on budget abort: %s", exc)
        ctx.state = "FAILED"
        ctx.error = (
            f"Token budget exhausted: {getattr(ctx, 'consumed_tokens', 0)}/{getattr(ctx, 'max_token_budget', 0)}"
        )
        store.save(ctx)
        alert = BudgetAlert(
            order_id=getattr(ctx, "order_id", ""),
            quote_id=getattr(ctx, "quote_id", ""),
            consumed_tokens=getattr(ctx, "consumed_tokens", 0),
            max_token_budget=getattr(ctx, "max_token_budget", 0),
            stage=getattr(ctx, "stage", "unknown"),
            triggered_at=time.time(),
        )
        logger.error(
            "budget alert: order=%s quote=%s consumed=%d/%d stage=%s",
            alert.order_id,
            alert.quote_id,
            alert.consumed_tokens,
            alert.max_token_budget,
            alert.stage,
        )
        return alert


class LeaseRecoveryScheduler:
    """Lease recovery scheduler for PAUSED_BY_LEASE runs."""

    @staticmethod
    def handle_lease_revoke(
        ctx: Any,
        terminate_sandbox: bool,
        lease_client: LeaseClientProtocol,
        store: ContextStoreProtocol,
    ) -> None:
        """Terminate sandbox, release lease, save resume_state, transition to PAUSED_BY_LEASE."""
        if terminate_sandbox:
            lease_id = getattr(ctx, "lease_id", None)
            if lease_id and lease_client:
                try:
                    lease_client.release(lease_id)
                except Exception as exc:
                    logger.warning("lease release failed on revoke: %s", exc)
        # save resume state for later recovery
        ctx.resume_state = {
            "stage": getattr(ctx, "stage", ""),
            "consumed_tokens": getattr(ctx, "consumed_tokens", 0),
            "current_node_id": getattr(ctx, "current_node_id", ""),
        }
        ctx.state = "PAUSED_BY_LEASE"
        store.save(ctx)
        logger.info(
            "lease revoked: order=%s paused_by_lease resume_state saved",
            getattr(ctx, "order_id", ""),
        )

    @staticmethod
    def tick_resume_paused(
        store: ContextStoreProtocol,
        lease_client: LeaseClientProtocol,
        budget_mb: int = 512,
    ) -> int:
        """FIFO resume loop: check factory mode, verify worktree, re-acquire lease,
        restore to saved state. Returns number of runs resumed."""
        if not lease_client.is_factory_mode_ready():
            return 0
        paused = store.list_by_state("PAUSED_BY_LEASE")
        resumed = 0
        for ctx in paused:
            worktree = getattr(ctx, "worktree_path", None)
            if not worktree or not Path(worktree).is_dir():
                ctx.state = "FAILED"
                ctx.error = "worktree missing on resume"
                store.save(ctx)
                logger.warning(
                    "resume failed: order=%s worktree missing",
                    getattr(ctx, "order_id", ""),
                )
                continue
            lease_id = lease_client.acquire_sandbox(getattr(ctx, "order_id", ""), budget_mb)
            if lease_id is None:
                # quota exhausted — stop trying (FIFO break)
                logger.info("resume quota exhausted, stopping FIFO resume")
                break
            ctx.lease_id = lease_id
            ctx.state = "RUNNING"
            store.save(ctx)
            resumed += 1
            logger.info(
                "resumed: order=%s lease=%s",
                getattr(ctx, "order_id", ""),
                lease_id,
            )
        return resumed
