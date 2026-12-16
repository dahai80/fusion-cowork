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


@pytest.mark.asyncio
async def test_harness_adapter_research_maps_score_to_citation_count():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    dossier = {
        "facets_required": 3,
        "facets_satisfied": 3,
        "citations": [
            "https://arxiv.org/abs/2401.00001",
            "https://arxiv.org/abs/2401.00002",
            "https://arxiv.org/abs/2401.00003",
            "https://arxiv.org/abs/2401.00004",
            "https://arxiv.org/abs/2401.00005",
        ],
        "inline_refs": [],
        "quant_metrics": 5,
    }
    out = await adapter.eval_research("j1", dossier)
    assert out.citation_count == 5
    assert out.passed is True


@pytest.mark.asyncio
async def test_harness_adapter_static_maps_to_port_shape():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    compile_resp = {
        "findings": [{"severity": "error", "slide_id": "s1", "code": "E_OVERFLOW", "message": "overflow"}],
        "page_count": 4,
        "diversity_ratio": 0.6,
    }
    out = await adapter.eval_static("j1", compile_resp)
    assert 0.0 <= out.static_score <= 1.0
    assert isinstance(out.blocking_slide_ids, list)
    assert out.error_count == 1


@pytest.mark.asyncio
async def test_harness_adapter_visual_groups_defects_by_slide_id():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    renders = [{"slide_id": "s1", "telemetry": {}, "vlm": {"overall": 0.4}}]
    out = await adapter.eval_visual("j1", renders, {})
    assert "s1" in out.failed_slide_defects
    assert isinstance(out.failed_slide_defects["s1"], list)
    assert out.passed is False


@pytest.mark.asyncio
async def test_compile_warnings_only_does_not_fail():
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter

    def handler(request):
        return httpx.Response(
            200,
            json={
                "deck_id": "d1",
                "revision": 1,
                "artifact": {},
                "diagnostics": [{"severity": "warning", "code": "W_FONT", "message": "x"}],
            },
        )

    adapter = OfficeHttpAdapter(base_url="http://office.test")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await adapter.compile_deck("j1", {"slides": []})
    assert out["deck_id"] == "d1"
    await adapter._client.aclose()
