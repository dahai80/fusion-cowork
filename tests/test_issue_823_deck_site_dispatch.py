# issue #823: office_research_deck workflow site dispatch — end-to-end coverage
# for the FSM-to-DAG split, adapter wiring, trace propagation, and human gates.

from __future__ import annotations

import json as _json
from unittest.mock import AsyncMock, patch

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


def _make_llm_response(content: dict | list, tokens: int = 42):
    from fusion_cowork.ai.mlx_client import LLMResponse

    return LLMResponse(
        content=_json.dumps(content),
        finish_reason="stop",
        usage={"completion_tokens": tokens, "prompt_tokens": 10},
    )


@pytest.mark.asyncio
async def test_studio_adapter_run_researcher_calls_mlx_and_returns_dossier_and_tokens():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    dossier = {"facets_required": 3, "facets_satisfied": 3, "citations": []}
    mock_resp = _make_llm_response(dossier, tokens=55)

    adapter = StudioHttpAdapter(trace_id="t-studio")
    with patch.object(adapter._mlx, "chat", new_callable=AsyncMock, return_value=mock_resp) as mock_chat:
        result, tokens = await adapter.run_researcher("j1", "AI deck research")
        mock_chat.assert_called_once()
        call_kwargs = mock_chat.call_args
        msgs = call_kwargs[1].get("messages") or call_kwargs[0][1]
        assert any("AI deck research" in str(m) for m in msgs)
    assert result == dossier
    assert tokens == 55


@pytest.mark.asyncio
async def test_studio_adapter_run_researcher_passes_gap_queries_in_prompt():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    dossier = {"facets_required": 2, "facets_satisfied": 2, "citations": [], "gap_queries": []}
    mock_resp = _make_llm_response(dossier)

    adapter = StudioHttpAdapter()
    with patch.object(adapter._mlx, "chat", new_callable=AsyncMock, return_value=mock_resp) as mock_chat:
        await adapter.run_researcher("j2", "topic", gap_queries=["missing facet A"])
        call_kwargs = mock_chat.call_args
        msgs = call_kwargs[1].get("messages") or call_kwargs[0][1]
        combined = " ".join(str(m) for m in msgs)
        assert "missing facet A" in combined


@pytest.mark.asyncio
async def test_studio_adapter_plan_ast_chunked_returns_ast_and_tokens():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    ast = {"slides": [{"slide_id": "s1", "layout": "title", "content": {}}]}
    mock_resp = _make_llm_response(ast, tokens=120)

    adapter = StudioHttpAdapter()
    with patch.object(adapter._mlx, "chat", new_callable=AsyncMock, return_value=mock_resp):
        result, tokens = await adapter.plan_ast_chunked("j3", "make a deck", schema={}, dossier={})
    assert result == ast
    assert tokens == 120


@pytest.mark.asyncio
async def test_studio_adapter_generate_slide_patches_returns_ops_list():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    ops = [{"op": "replace_slide", "slide_id": "s1", "content": {}}]
    mock_resp = _make_llm_response(ops, tokens=80)

    adapter = StudioHttpAdapter()
    with patch.object(adapter._mlx, "chat", new_callable=AsyncMock, return_value=mock_resp):
        result, tokens = await adapter.generate_slide_patches(
            "j4",
            schema={},
            current_ast={"slides": []},
            dirty_slide_ids=["s1"],
            diagnostics=[],
            visual_defects={},
            l1_instructions={},
        )
    assert result == ops
    assert tokens == 80


@pytest.mark.asyncio
async def test_studio_adapter_run_visual_qa_returns_report_and_tokens():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    report = {"overall_score": 0.85, "slide_assessments": []}
    mock_resp = _make_llm_response(report, tokens=200)

    adapter = StudioHttpAdapter()
    with patch.object(adapter._mlx, "chat", new_callable=AsyncMock, return_value=mock_resp):
        result, tokens = await adapter.run_visual_qa("j5", renders=[{"slide_id": "s1"}])
    assert result == report
    assert tokens == 200


@pytest.mark.asyncio
async def test_run_state_store_round_trips_deck_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
    from fusion_cowork.deck_pipeline.state import DeckJobState

    store = CoworkRunStateStore(run_id="r1")
    s = DeckJobState(job_id="j1", user_prompt="p", trace_id="t-1", gates_human=True)
    await store.save(s)
    loaded = await store.load("j1")
    assert loaded is not None
    assert loaded.trace_id == "t-1"
    assert loaded.gates_human is True


@pytest.mark.asyncio
async def test_run_state_store_load_returns_none_for_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore

    store = CoworkRunStateStore(run_id="r2")
    loaded = await store.load("nonexistent")
    assert loaded is None


@pytest.mark.asyncio
async def test_deck_triage_node_sets_route_mode():
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("deck_triage")
        assert node is not None
        with patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"themes": []}):
            result = await node.execute({"task_prompt": "深度调研 X 出报告", "trace_id": "t-1"})
        assert result.status.value == "success"
        state = result.data["deck_state"]
        assert state["route_mode"] == "deep_research"
        assert state["trace_id"] == "t-1"
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deck_research_node_closes_research_and_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.ports import ResearchGateResult
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(job_id="j-research", user_prompt="research X", state=JobState.RESEARCHING)
    dossier = {"sections": [{"title": "X", "content": "evidence"}], "citations": []}
    try:
        node = NodeRegistry.create("deck_research")
        assert node is not None
        with (
            patch.object(StudioHttpAdapter, "run_researcher", new_callable=AsyncMock, return_value=(dossier, 17)) as research,
            patch.object(
                HarnessLocalAdapter,
                "eval_research",
                new_callable=AsyncMock,
                return_value=ResearchGateResult(passed=True, citation_count=3),
            ),
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-research"})
        assert result.status.value == "success"
        out = result.data["deck_state"]
        assert out["state"] == "PLANNING_AST"
        assert out["research_dossier"] == dossier
        assert out["used_tokens"] == 17
        research.assert_awaited_once()
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deck_plan_compile_node_builds_ast_and_compiles(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-plan",
        user_prompt="make deck",
        state=JobState.PLANNING_AST,
        deck_schema={"slides": []},
        research_dossier={"sections": []},
    )
    ast = {"slides": [{"slide_id": "s1", "layout": "title", "content": {}}]}
    compiled = {
        "deck_id": "d-plan",
        "revision": 1,
        "artifact": {"pptx_uri": "office://d-plan/1"},
        "slide_manifest": [{"slide_id": "s1", "content_hash": "h1"}],
        "diagnostics": [],
    }
    try:
        node = NodeRegistry.create("deck_plan_compile")
        assert node is not None
        with (
            patch.object(StudioHttpAdapter, "plan_ast_chunked", new_callable=AsyncMock, return_value=(ast, 23)) as plan,
            patch.object(OfficeHttpAdapter, "compile_deck", new_callable=AsyncMock, return_value=compiled) as compile_deck,
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-plan"})
        assert result.status.value == "success"
        out = result.data["deck_state"]
        assert out["state"] == "GATE_STATIC"
        assert out["current_ast"] == ast
        assert out["deck_id"] == "d-plan"
        assert out["current_revision"] == 1
        assert out["used_tokens"] == 23
        plan.assert_awaited_once()
        compile_deck.assert_awaited_once()
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_resume_from_deck_state_skips_prior_phase(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-resume",
        user_prompt="research and make deck",
        state=JobState.PLANNING_AST,
        deck_schema={"slides": []},
        research_dossier={"sections": [{"title": "done", "content": "prior result"}]},
    )
    ast = {"slides": [{"slide_id": "s1", "layout": "title", "content": {}}]}
    compiled = {"deck_id": "d-resume", "revision": 1, "artifact": {}, "slide_manifest": [], "diagnostics": []}
    try:
        node = NodeRegistry.create("deck_plan_compile")
        assert node is not None
        with (
            patch.object(StudioHttpAdapter, "run_researcher", new_callable=AsyncMock) as research,
            patch.object(StudioHttpAdapter, "plan_ast_chunked", new_callable=AsyncMock, return_value=(ast, 0)),
            patch.object(OfficeHttpAdapter, "compile_deck", new_callable=AsyncMock, return_value=compiled),
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-resume"})
        assert result.status.value == "success"
        research.assert_not_awaited()
    finally:
        NodeRegistry.restore(snap)
