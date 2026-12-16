"""Runtime controls tests — issue #803."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pytest

from fusion_cowork.runtime_controls import (
    BudgetAlert,
    LeaseRecoveryScheduler,
    TokenBudgetExceededError,
    TokenBudgetGuard,
)


@dataclass
class FakeCtx:
    order_id: str = "order-1"
    quote_id: str = "quote-1"
    consumed_tokens: int = 0
    max_token_budget: int = 1000
    stage: str = "inference"
    state: str = "RUNNING"
    error: str = ""
    lease_id: Optional[str] = "lease-1"
    worktree_path: Optional[str] = "/tmp/worktree"
    resume_state: Optional[Dict[str, Any]] = None
    current_node_id: str = "node-1"


class FakeLeaseClient:
    def __init__(self, ready: bool = True, quota: int = 2):
        self.ready = ready
        self.quota = quota
        self.acquired: List[str] = []
        self.released: List[str] = []

    def is_factory_mode_ready(self) -> bool:
        return self.ready

    def acquire_sandbox(self, order_id: str, budget_mb: int) -> Optional[str]:
        if len(self.acquired) >= self.quota:
            return None
        lease_id = f"lease-{len(self.acquired) + 1}"
        self.acquired.append(lease_id)
        return lease_id

    def release(self, lease_id: str) -> None:
        self.released.append(lease_id)


class FakeStore:
    def __init__(self):
        self.saved: List[Any] = []
        self.by_state: Dict[str, List[Any]] = {}

    def save(self, ctx: Any) -> None:
        self.saved.append(ctx)
        self.by_state.setdefault(ctx.state, []).append(ctx)

    def list_by_state(self, state: str) -> List[Any]:
        return self.by_state.get(state, [])


class TestTokenBudgetGuard:
    def test_check_before_call_within_budget(self):
        ctx = FakeCtx(consumed_tokens=500, max_token_budget=1000)
        TokenBudgetGuard.check_before_call(ctx)  # no raise

    def test_check_before_call_exhausted(self):
        ctx = FakeCtx(consumed_tokens=1000, max_token_budget=1000)
        with pytest.raises(TokenBudgetExceededError, match="Token budget exhausted"):
            TokenBudgetGuard.check_before_call(ctx)

    def test_check_before_call_unlimited(self):
        ctx = FakeCtx(consumed_tokens=5000, max_token_budget=0)
        TokenBudgetGuard.check_before_call(ctx)  # no raise

    def test_record_usage_within_budget(self):
        ctx = FakeCtx(consumed_tokens=500, max_token_budget=1000)
        TokenBudgetGuard.record_usage(ctx, 100, 200)
        assert ctx.consumed_tokens == 800

    def test_record_usage_breach(self):
        ctx = FakeCtx(consumed_tokens=900, max_token_budget=1000)
        with pytest.raises(TokenBudgetExceededError):
            TokenBudgetGuard.record_usage(ctx, 100, 100)

    def test_abort_on_breach_releases_lease(self):
        ctx = FakeCtx(consumed_tokens=1500, max_token_budget=1000)
        lease_client = FakeLeaseClient()
        store = FakeStore()
        alert = TokenBudgetGuard.abort_on_breach(ctx, lease_client, store)
        assert isinstance(alert, BudgetAlert)
        assert alert.consumed_tokens == 1500
        assert ctx.state == "FAILED"
        assert "lease-1" in lease_client.released
        assert len(store.saved) == 1


class TestLeaseRecoveryScheduler:
    def test_handle_lease_revoke(self):
        ctx = FakeCtx()
        lease_client = FakeLeaseClient()
        store = FakeStore()
        LeaseRecoveryScheduler.handle_lease_revoke(ctx, True, lease_client, store)
        assert ctx.state == "PAUSED_BY_LEASE"
        assert ctx.resume_state is not None
        assert ctx.resume_state["stage"] == "inference"
        assert "lease-1" in lease_client.released
        assert len(store.saved) == 1

    def test_tick_resume_paused_success(self, tmp_path):
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        ctx = FakeCtx(state="PAUSED_BY_LEASE", worktree_path=str(worktree), resume_state={"stage": "inference"})
        store = FakeStore()
        store.by_state["PAUSED_BY_LEASE"] = [ctx]
        lease_client = FakeLeaseClient(ready=True, quota=2)
        resumed = LeaseRecoveryScheduler.tick_resume_paused(store, lease_client)
        assert resumed == 1
        assert ctx.state == "RUNNING"
        assert ctx.lease_id is not None

    def test_tick_resume_paused_quota_exhausted(self, tmp_path):
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        ctx1 = FakeCtx(order_id="order-1", state="PAUSED_BY_LEASE", worktree_path=str(worktree), resume_state={})
        ctx2 = FakeCtx(order_id="order-2", state="PAUSED_BY_LEASE", worktree_path=str(worktree), resume_state={})
        store = FakeStore()
        store.by_state["PAUSED_BY_LEASE"] = [ctx1, ctx2]
        lease_client = FakeLeaseClient(ready=True, quota=1)
        resumed = LeaseRecoveryScheduler.tick_resume_paused(store, lease_client)
        assert resumed == 1  # only first resumed, quota exhausted
        assert ctx1.state == "RUNNING"
        assert ctx2.state == "PAUSED_BY_LEASE"  # unchanged

    def test_tick_resume_paused_missing_worktree(self):
        ctx = FakeCtx(state="PAUSED_BY_LEASE", worktree_path=None, resume_state={})
        store = FakeStore()
        store.by_state["PAUSED_BY_LEASE"] = [ctx]
        lease_client = FakeLeaseClient(ready=True)
        resumed = LeaseRecoveryScheduler.tick_resume_paused(store, lease_client)
        assert resumed == 0
        assert ctx.state == "FAILED"
        assert "worktree missing" in ctx.error

    def test_tick_resume_paused_not_ready(self, tmp_path):
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        ctx = FakeCtx(state="PAUSED_BY_LEASE", worktree_path=str(worktree), resume_state={})
        store = FakeStore()
        store.by_state["PAUSED_BY_LEASE"] = [ctx]
        lease_client = FakeLeaseClient(ready=False)
        resumed = LeaseRecoveryScheduler.tick_resume_paused(store, lease_client)
        assert resumed == 0
        assert ctx.state == "PAUSED_BY_LEASE"  # unchanged

    @pytest.mark.parametrize("worktree", ["", "/path/that/does/not/exist/823"])
    def test_tick_resume_paused_rejects_invalid_worktree(self, worktree):
        ctx = FakeCtx(state="PAUSED_BY_LEASE", worktree_path=worktree, resume_state={})
        store = FakeStore()
        store.by_state["PAUSED_BY_LEASE"] = [ctx]
        lease_client = FakeLeaseClient(ready=True)
        resumed = LeaseRecoveryScheduler.tick_resume_paused(store, lease_client)
        assert resumed == 0
        assert ctx.state == "FAILED"
        assert "worktree missing" in ctx.error
        assert lease_client.acquired == []
