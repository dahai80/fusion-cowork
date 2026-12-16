"""Tests for issue #835: MLXExecutor wiring into TokenBudgetGuard."""

import pytest

from fusion_cowork.orchestrator.executors import MLXExecutor


class Ctx:
    def __init__(self, max_token_budget=0):
        self.consumed_tokens = 0
        self.max_token_budget = max_token_budget
        self.state = "RUNNING"
        self.saved = 0


class FakeLease:
    def __init__(self):
        self.released = []

    def is_factory_mode_ready(self):
        return True

    def acquire_sandbox(self, order_id, budget_mb):
        return "lease-1"

    def release(self, lease_id):
        self.released.append(lease_id)


class FakeStore:
    def __init__(self):
        self.saved = []

    def save(self, ctx):
        self.saved.append(ctx)

    def list_by_state(self, state):
        return []


def _patch_factory(monkeypatch, usage):
    """Patch FusionMLXClient used inside MLXExecutor.__call__."""
    from fusion_cowork.ai.mlx_client import LLMResponse

    class FakeClient:
        created = []

        def __init__(self):
            self.settlements = []
            FakeClient.created.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def list_models(self):
            return [{"id": "m1"}]

        async def chat(self, model, messages, settlement=None, **kwargs):
            if settlement is not None:
                self.settlements.append(settlement)
                if usage:
                    settlement.accept_usage(usage)
                    settlement.mark_done()
            return LLMResponse(content="ok", usage=dict(usage or {}))

    import fusion_cowork.ai.mlx_client as mlx_mod

    monkeypatch.setattr(mlx_mod, "FusionMLXClient", FakeClient)
    # executors.py imports FusionMLXClient lazily inside __call__ from ..ai package
    import fusion_cowork.ai as ai_pkg

    monkeypatch.setattr(ai_pkg, "FusionMLXClient", FakeClient)
    return FakeClient


class TestMLXExecutorGuard:
    @pytest.mark.asyncio
    async def test_usage_settled_into_ctx_once(self, monkeypatch):
        _patch_factory(monkeypatch, {"prompt_tokens": 10, "completion_tokens": 5})
        ctx = Ctx()
        ex = MLXExecutor(budget_ctx=ctx)
        result = await ex({"prompt": "hello", "task_type": "summarize"})
        assert result["status"] == "completed"
        assert ctx.consumed_tokens == 15

    @pytest.mark.asyncio
    async def test_breach_hard_cutoff_failed_persisted(self, monkeypatch):
        _patch_factory(monkeypatch, {"prompt_tokens": 100, "completion_tokens": 50})
        ctx = Ctx(max_token_budget=100)
        store = FakeStore()
        lease = FakeLease()
        ex = MLXExecutor(budget_ctx=ctx, lease_client=lease, store=store)
        result = await ex({"prompt": "hello", "task_type": "summarize"})
        assert result["status"] == "failed"
        assert ctx.state == "FAILED"
        assert len(store.saved) == 1
        assert lease.released == []
        assert result["budget_alert"]["consumed_tokens"] == 150

    @pytest.mark.asyncio
    async def test_pre_call_check_blocks_before_inference(self, monkeypatch):
        fake = _patch_factory(monkeypatch, {"prompt_tokens": 0, "completion_tokens": 0})
        ctx = Ctx(max_token_budget=10)
        ctx.consumed_tokens = 10
        ex = MLXExecutor(budget_ctx=ctx)
        result = await ex({"prompt": "hello"})
        assert result["status"] == "failed"
        assert "budget" in result["error"].lower()
        assert fake.created == []

    @pytest.mark.asyncio
    async def test_no_ctx_no_guard_no_regression(self, monkeypatch):
        _patch_factory(monkeypatch, {})
        ex = MLXExecutor()
        result = await ex({"prompt": "hello", "task_type": "summarize"})
        assert result["status"] == "completed"

    @pytest.mark.asyncio
    async def test_breach_without_store_still_fails(self, monkeypatch):
        _patch_factory(monkeypatch, {"prompt_tokens": 100, "completion_tokens": 50})
        ctx = Ctx(max_token_budget=100)
        ex = MLXExecutor(budget_ctx=ctx)
        result = await ex({"prompt": "hello"})
        assert result["status"] == "failed"
        assert "budget_alert" not in result
