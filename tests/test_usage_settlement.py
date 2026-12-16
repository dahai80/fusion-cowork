"""Tests for issue #835: usage settlement — idempotent token accounting."""

import httpx
import pytest

from fusion_cowork.ai.mlx_client import FusionMLXClient
from fusion_cowork.ai.usage_settlement import (
    STATUS_EXACT,
    STATUS_INCOMPLETE,
    STATUS_UNKNOWN,
    UsageSettlement,
)
from fusion_cowork.runtime_controls import TokenBudgetExceededError


class Ctx:
    def __init__(self, max_token_budget=0):
        self.consumed_tokens = 0
        self.max_token_budget = max_token_budget


def _sse(*frames: str) -> httpx.Response:
    body = "".join(f"data: {f}\n\n" for f in frames)
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _client_with(handler) -> FusionMLXClient:
    import fusion_cowork.ai.mlx_client as mod

    original = mod._HAS_FUSION_CORE
    mod._HAS_FUSION_CORE = False
    client = FusionMLXClient(base_url="http://test/v1", api_key="k")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test/v1")
    client._restore_core = original
    return client


class TestUsageSettlement:
    def test_exact_single_frame_settles_once(self):
        s = UsageSettlement()
        assert s.accept_usage({"prompt_tokens": 10, "completion_tokens": 5}) is True
        s.mark_done()
        ctx = Ctx()
        outcome = s.settle(ctx)
        assert outcome.status == STATUS_EXACT
        assert ctx.consumed_tokens == 15
        s.settle(ctx)
        assert ctx.consumed_tokens == 15

    def test_duplicate_identical_frame_ignored(self):
        s = UsageSettlement()
        s.accept_usage({"prompt_tokens": 10, "completion_tokens": 5})
        assert s.accept_usage({"prompt_tokens": 10, "completion_tokens": 5}) is False
        s.mark_done()
        assert s.outcome().prompt_tokens == 10

    def test_cumulative_frames_last_wins_never_summed(self):
        s = UsageSettlement()
        s.accept_usage({"prompt_tokens": 10, "completion_tokens": 2})
        s.accept_usage({"prompt_tokens": 10, "completion_tokens": 5})
        s.mark_done()
        outcome = s.outcome()
        assert outcome.completion_tokens == 5
        ctx = Ctx()
        s.settle(ctx)
        assert ctx.consumed_tokens == 15

    def test_invalid_frames_rejected(self):
        s = UsageSettlement()
        assert s.accept_usage("nope") is False
        assert s.accept_usage({"prompt_tokens": -1, "completion_tokens": 1}) is False
        assert s.accept_usage({"prompt_tokens": True, "completion_tokens": 1}) is False
        assert s.accept_usage({}) is False
        s.mark_done()
        assert s.outcome().status == STATUS_UNKNOWN

    def test_incomplete_never_settles_exact(self):
        s = UsageSettlement()
        s.accept_usage({"prompt_tokens": 10, "completion_tokens": 5})
        s.mark_incomplete("disconnect")
        ctx = Ctx()
        outcome = s.settle(ctx)
        assert outcome.status == STATUS_INCOMPLETE
        assert ctx.consumed_tokens == 0

    def test_done_without_usage_unknown(self):
        s = UsageSettlement()
        s.mark_done()
        assert s.outcome().status == STATUS_UNKNOWN
        assert s.outcome().reason == "no usage frame received"

    def test_cached_tokens_preserved(self):
        s = UsageSettlement()
        s.accept_usage({"prompt_tokens": 10, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 8}})
        s.mark_done()
        assert s.outcome().cached_tokens == 8

    def test_settle_breach_raises(self):
        s = UsageSettlement()
        s.accept_usage({"prompt_tokens": 100, "completion_tokens": 50})
        s.mark_done()
        ctx = Ctx(max_token_budget=100)
        with pytest.raises(TokenBudgetExceededError):
            s.settle(ctx)
        assert ctx.consumed_tokens == 150

    def test_truncate_drops_failed_attempt_frames(self):
        s = UsageSettlement()
        s.accept_usage({"prompt_tokens": 1, "completion_tokens": 1})
        s.truncate_to(0)
        assert s.frame_count() == 0


class TestStreamChatUsage:
    @pytest.mark.asyncio
    async def test_stream_options_sent_and_usage_parsed(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["payload"] = request.read()
            return _sse(
                '{"choices":[{"delta":{"content":"Hi"}}]}',
                '{"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}',
                "[DONE]",
            )

        client = _client_with(handler)
        try:
            s = UsageSettlement()
            chunks = [c async for c in client.stream_chat("m", [{"role": "user", "content": "x"}], settlement=s)]
            assert chunks == ["Hi"]
            import json

            payload = json.loads(captured["payload"])
            assert payload["stream_options"] == {"include_usage": True}
            outcome = s.outcome()
            assert outcome.status == STATUS_EXACT
            assert (outcome.prompt_tokens, outcome.completion_tokens) == (7, 3)
        finally:
            import fusion_cowork.ai.mlx_client as mod

            mod._HAS_FUSION_CORE = client._restore_core
            await client.close()

    @pytest.mark.asyncio
    async def test_duplicate_usage_frames_not_summed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return _sse(
                '{"choices":[{"delta":{"content":"a"}}],"usage":{"prompt_tokens":7,"completion_tokens":1}}',
                '{"choices":[{"delta":{"content":"b"}}],"usage":{"prompt_tokens":7,"completion_tokens":3}}',
                "[DONE]",
            )

        client = _client_with(handler)
        try:
            s = UsageSettlement()
            _ = [c async for c in client.stream_chat("m", [{"role": "user", "content": "x"}], settlement=s)]
            ctx = Ctx()
            outcome = s.settle(ctx)
            assert ctx.consumed_tokens == 10
            assert outcome.completion_tokens == 3
        finally:
            import fusion_cowork.ai.mlx_client as mod

            mod._HAS_FUSION_CORE = client._restore_core
            await client.close()

    @pytest.mark.asyncio
    async def test_no_done_marks_incomplete(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return _sse('{"choices":[{"delta":{"content":"partial"}}]}')

        client = _client_with(handler)
        try:
            s = UsageSettlement()
            _ = [c async for c in client.stream_chat("m", [{"role": "user", "content": "x"}], settlement=s)]
            assert s.outcome().status == STATUS_INCOMPLETE
        finally:
            import fusion_cowork.ai.mlx_client as mod

            mod._HAS_FUSION_CORE = client._restore_core
            await client.close()

    @pytest.mark.asyncio
    async def test_text_api_unchanged_without_settlement(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return _sse('{"choices":[{"delta":{"content":"ok"}}]}', "[DONE]")

        client = _client_with(handler)
        try:
            chunks = [c async for c in client.stream_chat("m", [{"role": "user", "content": "x"}])]
            assert chunks == ["ok"]
        finally:
            import fusion_cowork.ai.mlx_client as mod

            mod._HAS_FUSION_CORE = client._restore_core
            await client.close()


class TestNonStreamingSettlement:
    @pytest.mark.asyncio
    async def test_chat_settles_usage(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                },
            )

        client = _client_with(handler)
        try:
            s = UsageSettlement()
            resp = await client.chat("m", [{"role": "user", "content": "x"}], settlement=s)
            assert resp.content == "done"
            ctx = Ctx()
            outcome = s.settle(ctx)
            assert outcome.status == STATUS_EXACT
            assert ctx.consumed_tokens == 16
        finally:
            import fusion_cowork.ai.mlx_client as mod

            mod._HAS_FUSION_CORE = client._restore_core
            await client.close()

    @pytest.mark.asyncio
    async def test_chat_without_usage_incomplete(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}]})

        client = _client_with(handler)
        try:
            s = UsageSettlement()
            await client.chat("m", [{"role": "user", "content": "x"}], settlement=s)
            assert s.outcome().status == STATUS_INCOMPLETE
        finally:
            import fusion_cowork.ai.mlx_client as mod

            mod._HAS_FUSION_CORE = client._restore_core
            await client.close()
