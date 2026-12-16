# issue #823: office_research_deck workflow site dispatch — end-to-end coverage
# for the FSM-to-DAG split, adapter wiring, trace propagation, and human gates.

from __future__ import annotations

import httpx
import pytest


def test_deck_job_state_carries_trace_id_and_gates_human():
    from fusion_cowork.deck_pipeline.state import DeckJobState

    s = DeckJobState(job_id="j1", user_prompt="p")
    assert s.trace_id == ""
    assert s.gates_human is False
    s2 = DeckJobState(job_id="j2", user_prompt="p", trace_id="t-1", gates_human=True)
    assert s2.trace_id == "t-1"
    assert s2.gates_human is True


@pytest.mark.asyncio
async def test_office_adapter_compile_calls_correct_url_and_propagates_trace():
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter

    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["trace"] = request.headers.get("x-trace-id", "")
        return httpx.Response(200, json={"deck_id": "d1", "revision": 1, "artifact": {}, "diagnostics": []})

    adapter = OfficeHttpAdapter(base_url="http://office.test", trace_id="t-abc")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await adapter.compile_deck("j1", {"slides": []})
    assert captured["url"] == "http://office.test/v1/decks/compile"
    assert captured["trace"] == "t-abc"
    assert out["deck_id"] == "d1"
    await adapter._client.aclose()
