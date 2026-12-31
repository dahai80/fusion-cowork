# issue #823: office_research_deck workflow site dispatch — end-to-end coverage
# for the FSM-to-DAG split, adapter wiring, trace propagation, and human gates.

from __future__ import annotations

import json as _json
import re
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest


def test_harness_dependency_includes_deck_gates():
    project = tomllib.loads(Path(__file__).parents[1].joinpath("pyproject.toml").read_text())
    plugins = project["project"]["optional-dependencies"]["plugins"]
    harness_pins = [p for p in plugins if p.startswith("fusion-harness>=")]
    assert harness_pins, "fusion-harness pin missing from plugins"
    version = harness_pins[0].split(">=")[1]
    parts = tuple(int(x) for x in version.split("."))
    assert parts >= (0, 55, 0), f"fusion-harness {version} < 0.55.0 required for deck gates"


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
async def test_harness_adapter_visual_uses_separate_studio_assessments():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    renders = [{"slide_id": "s1", "telemetry": {}}]
    report = {"slide_assessments": [{"slide_id": "s1", "overall": 0.2, "defects": ["overflow"]}]}
    out = await adapter.eval_visual("j1", renders, report)
    assert out.passed is False
    assert out.failed_slide_defects["s1"]


@pytest.mark.asyncio
async def test_research_retry_normalizes_string_citations_and_fallback():
    from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
    from fusion_cowork.deck_pipeline.ports import ResearchGateResult
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState

    class Store:
        async def save(self, state):
            pass

    class Harness:
        async def eval_research(self, job_id, dossier, user_prompt="", corpus_texts=None, extra_latin_terms=None):
            return ResearchGateResult(passed=False, citation_count=1, gap_queries=["more"])

    class Studio:
        def __init__(self):
            self.calls = 0

        async def run_researcher(self, job_id, prompt, gap_queries=None, tenant_id=""):
            self.calls += 1
            url = f"https://example.test/source-{self.calls}"
            return {"sections": [], "citations": [url], "inline_refs": []}, 1

    state = DeckJobState(
        job_id="j-citation-retry",
        user_prompt="p",
        state=JobState.RESEARCHING,
        budget={"max_research_retries": 1},
    )
    orchestrator = DeckOrchestrator(office=None, studio=Studio(), harness=Harness(), store=Store())
    await orchestrator.run_phase(state, [JobState.RESEARCHING, JobState.GATE_RESEARCH])
    citations = state.research_dossier["citations"]
    assert len(citations) == 2
    assert len({c["ref_id"] for c in citations}) == 2
    assert all(c["url"].startswith("https://example.test/") for c in citations)
    fallback = orchestrator._render_l4_fallback_markdown(state)
    assert "https://example.test/source-1" in fallback


@pytest.mark.asyncio
async def test_deck_triage_excludes_wait_before_node_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("deck_triage")
        assert node is not None
        with (
            patch("fusion_cowork.deck_pipeline.orchestrator.time.monotonic", return_value=7.0) as monotonic,
            patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"slides": []}),
        ):
            result = await node.execute(
                {
                    "task_prompt": "p",
                    "run_id": "r-wall",
                    "deck_state": {"started_monotonic": 1.0, "budget": {"max_wall_sec": 5}},
                }
            )
        assert result.status.value == "success"
        assert result.data["deck_state"]["state"] == "PLANNING_AST"
        assert "L3_GLOBAL_BUDGET_EXHAUSTED" not in result.data["deck_state"]["degradation_flags"]
        assert result.data["deck_state"]["active_wall_sec"] == 0.0
        monotonic.assert_called()
    finally:
        NodeRegistry.restore(snap)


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


class _FakeStudio:
    # issue #906: studio role HTTP stub — submit/poll/result contract for all
    # four roles, with captured requests for header/body assertions.
    def __init__(self, result_payload: dict, tokens: int = 42, statuses=None):
        self.result_payload = result_payload
        self.tokens = tokens
        self.statuses = statuses or ["pending", "completed"]
        self.requests: list[dict] = []

    def transport(self) -> httpx.MockTransport:
        outer = self

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            outer.requests.append(
                {
                    "method": request.method,
                    "path": path,
                    "trace": request.headers.get("x-trace-id", ""),
                    "api_key": request.headers.get("x-api-key", ""),
                    "body": _json.loads(request.content.decode("utf-8")) if request.content else {},
                }
            )
            if request.method == "POST" and path.startswith("/v1/roles/") and path.endswith("/runs"):
                return httpx.Response(
                    202,
                    json={"run_id": "run-1", "role": path.split("/")[3], "status": "pending", "trace_id": ""},
                )
            if request.method == "GET" and path == "/v1/roles/runs/run-1":
                status = outer.statuses.pop(0) if outer.statuses else "completed"
                return httpx.Response(200, json={"run_id": "run-1", "status": status})
            if request.method == "GET" and path == "/v1/roles/runs/run-1/result":
                return httpx.Response(
                    200,
                    json={
                        "run_id": "run-1",
                        "role": "researcher",
                        "status": "completed",
                        "result": dict(outer.result_payload, total_tokens=outer.tokens),
                    },
                )
            return httpx.Response(404, json={"error": "no route"})

        return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_studio_adapter_run_researcher_submits_to_studio_and_returns_dossier_and_tokens():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    dossier = {"facets_required": 3, "facets_satisfied": 3, "citations": []}
    fake = _FakeStudio({"dossier": dossier}, tokens=55)

    adapter = StudioHttpAdapter(
        base_url="http://studio.test", trace_id="t-studio", api_key="k-906", transport=fake.transport()
    )
    result, tokens = await adapter.run_researcher("j1", "AI deck research")
    await adapter.aclose()

    submit = next(r for r in fake.requests if r["method"] == "POST")
    assert submit["path"] == "/v1/roles/researcher/runs"
    assert submit["body"]["prompt"] == "AI deck research"
    assert submit["trace"] == "t-studio"
    assert submit["api_key"] == "k-906"
    assert result == dossier
    assert tokens == 55


@pytest.mark.asyncio
async def test_studio_adapter_run_researcher_passes_gap_queries_and_tenant():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    fake = _FakeStudio({"dossier": {"citations": []}})
    adapter = StudioHttpAdapter(base_url="http://studio.test", transport=fake.transport())
    await adapter.run_researcher("j2", "topic", gap_queries=["missing facet A"], tenant_id="tenant-9")
    await adapter.aclose()

    submit = next(r for r in fake.requests if r["method"] == "POST")
    assert submit["body"]["gap_queries"] == ["missing facet A"]
    assert submit["body"]["tenant_id"] == "tenant-9"


@pytest.mark.asyncio
async def test_studio_adapter_prefers_total_token_usage():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    fake = _FakeStudio({"deck": {"slides": []}}, tokens=120)
    adapter = StudioHttpAdapter(base_url="http://studio.test", transport=fake.transport())
    _, tokens = await adapter.plan_ast_chunked("j-total", "p", schema={}, dossier={})
    await adapter.aclose()
    assert tokens == 120


@pytest.mark.asyncio
async def test_studio_adapter_binds_deck_trace_header():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    fake = _FakeStudio({"dossier": {"citations": []}})
    adapter = StudioHttpAdapter(base_url="http://studio.test", trace_id="deck.Trace_823", transport=fake.transport())
    await adapter.run_researcher("j-trace", "p")
    await adapter.aclose()
    traces = {r["trace"] for r in fake.requests}
    assert traces == {"deck.Trace_823"}


@pytest.mark.asyncio
async def test_studio_adapter_plan_ast_chunked_returns_deck_and_tokens():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    ast = {"slides": [{"slide_id": "s1", "layout": "title", "content": {}}]}
    fake = _FakeStudio({"deck": ast}, tokens=120)
    adapter = StudioHttpAdapter(base_url="http://studio.test", transport=fake.transport())
    result, tokens = await adapter.plan_ast_chunked("j3", "make a deck", schema={}, dossier={})
    await adapter.aclose()
    assert result == ast
    assert tokens == 120


@pytest.mark.asyncio
async def test_studio_adapter_generate_slide_patches_maps_gate_findings():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    ops = [{"op": "replace_slide", "slide_id": "s1", "content": {}}]
    fake = _FakeStudio({"operations": ops}, tokens=80)
    adapter = StudioHttpAdapter(base_url="http://studio.test", transport=fake.transport())
    result, tokens = await adapter.generate_slide_patches(
        "j4",
        schema={},
        current_ast={"slides": []},
        dirty_slide_ids=["s1"],
        diagnostics=[{"gate": "static"}],
        visual_defects={},
        l1_instructions={},
    )
    await adapter.aclose()
    submit = next(r for r in fake.requests if r["method"] == "POST")
    assert submit["body"]["gate_findings"] == [{"gate": "static"}]
    assert submit["body"]["dirty_slide_ids"] == ["s1"]
    assert result == ops
    assert tokens == 80


@pytest.mark.asyncio
async def test_studio_adapter_run_visual_qa_fetches_images_and_returns_assessments():
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter

    assessments = {"s1": {"issues": ["contrast"], "score": 0.8}}
    fake = _FakeStudio({"slide_assessments": assessments}, tokens=200)

    async def fetcher(uri: str) -> bytes:
        return b"png-bytes-" + uri.encode()

    adapter = StudioHttpAdapter(base_url="http://studio.test", transport=fake.transport())
    result, tokens = await adapter.run_visual_qa(
        "j5",
        renders=[{"slide_id": "s1", "image_uri": "/v1/decks/d1/preview/p00.png"}],
        image_fetcher=fetcher,
    )
    await adapter.aclose()

    submit = next(r for r in fake.requests if r["method"] == "POST")
    assert submit["path"] == "/v1/roles/visual-qa/runs"
    assert submit["body"]["slides"] == [
        {
            "slide_id": "s1",
            "image_b64": __import__("base64").b64encode(b"png-bytes-/v1/decks/d1/preview/p00.png").decode(),
        }
    ]
    assert result["slide_assessments"] == [{"issues": ["contrast"], "score": 0.8, "slide_id": "s1"}]
    assert tokens == 200


@pytest.mark.asyncio
async def test_studio_adapter_role_failure_fails_visible():
    from fusion_cowork.deck_pipeline.adapters.studio_http import RoleRunFailed, StudioHttpAdapter

    fake = _FakeStudio({}, statuses=["failed"])
    adapter = StudioHttpAdapter(base_url="http://studio.test", transport=fake.transport())
    with pytest.raises(RoleRunFailed):
        await adapter.run_researcher("j6", "p")
    await adapter.aclose()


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
            patch.object(
                StudioHttpAdapter, "run_researcher", new_callable=AsyncMock, return_value=(dossier, 17)
            ) as research,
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
            patch.object(
                OfficeHttpAdapter, "compile_deck", new_callable=AsyncMock, return_value=compiled
            ) as compile_deck,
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


@pytest.mark.asyncio
async def test_deck_static_patch_node_closes_static_retry_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.ports import StaticGateResult
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-static",
        user_prompt="make deck",
        state=JobState.GATE_STATIC,
        deck_schema={"slides": []},
        current_ast={"slides": [{"slide_id": "s1", "layout": "title", "content": {}}]},
        deck_id="d-static",
        current_revision=1,
        current_pptx_uri="office://d-static/1",
        slide_manifest=[{"slide_id": "s1", "content_hash": "h1"}],
        last_diagnostics=[{"severity": "error", "slide_id": "s1", "code": "E_OVERFLOW"}],
        dirty_slide_ids=["s1"],
    )
    patched = {
        "new_revision": 2,
        "artifact": {"pptx_uri": "office://d-static/2"},
        "diagnostics": [],
        "previews": [],
    }
    try:
        node = NodeRegistry.create("deck_static_patch")
        assert node is not None
        with (
            patch.object(
                HarnessLocalAdapter,
                "eval_static",
                new_callable=AsyncMock,
                side_effect=[
                    StaticGateResult(passed=False, static_score=0.2, blocking_slide_ids=["s1"]),
                    StaticGateResult(passed=True, static_score=0.95),
                ],
            ),
            patch.object(
                StudioHttpAdapter,
                "generate_slide_patches",
                new_callable=AsyncMock,
                return_value=(
                    [
                        {
                            "op": "replace_slide",
                            "slide_id": "s1",
                            "slide": {
                                "slide_id": "s1",
                                "title": "fixed",
                                "layout": "chart_callout",
                                "body": {
                                    "kind": "chart_callout",
                                    "chart": {
                                        "chart_type": "bar",
                                        "categories": ["a", "b"],
                                        "series": [{"name": "x", "values": [1.0, 2.0]}],
                                    },
                                    "insights": [{"heading": "h", "detail": "d"}],
                                },
                            },
                        }
                    ],
                    31,
                ),
            ),
            patch.object(OfficeHttpAdapter, "patch_slide", new_callable=AsyncMock, return_value=patched) as patch_slide,
            patch.object(
                OfficeHttpAdapter,
                "get_manifest",
                new_callable=AsyncMock,
                return_value=(2, [{"slide_id": "s1", "content_hash": "h2"}]),
            ),
            patch.object(
                OfficeHttpAdapter,
                "render_preview",
                new_callable=AsyncMock,
                return_value={"renders": [{"slide_id": "s1"}]},
            ),
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-static"})
        assert result.status.value == "success"
        out = result.data["deck_state"]
        assert out["state"] == "VISUAL_REVIEW"
        assert out["current_revision"] == 2
        assert out["current_ast"]["slides"][0]["title"] == "fixed"
        assert out["best_revision"]["ast"]["slides"][0]["title"] == "fixed"
        assert out["used_tokens"] == 31
        patch_slide.assert_awaited_once()
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deck_visual_patch_node_closes_visual_retry_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.ports import StaticGateResult, VisualGateResult
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-visual",
        user_prompt="make deck",
        state=JobState.VISUAL_REVIEW,
        deck_schema={"slides": []},
        current_ast={"slides": [{"slide_id": "s1", "layout": "title", "content": {}}]},
        deck_id="d-visual",
        current_revision=1,
        current_pptx_uri="office://d-visual/1",
        slide_manifest=[{"slide_id": "s1", "content_hash": "h1"}],
        pending_previews=[{"slide_id": "s1"}],
        last_static_score=0.9,
        dirty_slide_ids=["s1"],
    )
    patched = {
        "new_revision": 2,
        "artifact": {"pptx_uri": "office://d-visual/2"},
        "diagnostics": [],
        "previews": [{"slide_id": "s1"}],
    }
    try:
        node = NodeRegistry.create("deck_visual_patch")
        assert node is not None
        with (
            patch.object(
                StudioHttpAdapter, "run_visual_qa", new_callable=AsyncMock, return_value=({"overall_score": 0.95}, 19)
            ),
            patch.object(
                HarnessLocalAdapter,
                "eval_visual",
                new_callable=AsyncMock,
                side_effect=[
                    VisualGateResult(passed=False, visual_score=0.2, failed_slide_defects={"s1": ["overflow"]}),
                    VisualGateResult(passed=True, visual_score=0.95),
                ],
            ),
            patch.object(
                StudioHttpAdapter,
                "generate_slide_patches",
                new_callable=AsyncMock,
                return_value=(
                    [
                        {
                            "op": "replace_slide",
                            "slide_id": "s1",
                            "slide": {
                                "slide_id": "s1",
                                "title": "visual fixed",
                                "layout": "chart_callout",
                                "body": {
                                    "kind": "chart_callout",
                                    "chart": {
                                        "chart_type": "bar",
                                        "categories": ["a", "b"],
                                        "series": [{"name": "x", "values": [1.0, 2.0]}],
                                    },
                                    "insights": [{"heading": "h", "detail": "d"}],
                                },
                            },
                        }
                    ],
                    29,
                ),
            ),
            patch.object(OfficeHttpAdapter, "patch_slide", new_callable=AsyncMock, return_value=patched) as patch_slide,
            patch.object(
                OfficeHttpAdapter,
                "get_manifest",
                new_callable=AsyncMock,
                return_value=(2, [{"slide_id": "s1", "content_hash": "h2"}]),
            ),
            patch.object(
                HarnessLocalAdapter,
                "eval_static",
                new_callable=AsyncMock,
                return_value=StaticGateResult(passed=True, static_score=0.9),
            ),
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-visual"})
        assert result.status.value == "success"
        out = result.data["deck_state"]
        assert out["state"] == "DELIVERED"
        assert out["current_revision"] == 2
        assert out["current_ast"]["slides"][0]["title"] == "visual fixed"
        assert out["used_tokens"] == 67
        patch_slide.assert_awaited_once()
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_visual_patch_from_rendering_preview_reviews_new_preview(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.ports import VisualGateResult
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-render-review",
        user_prompt="p",
        state=JobState.RENDERING_PREVIEW,
        deck_id="d-render",
        current_revision=2,
        current_pptx_uri="office://d-render/2",
        current_ast={"slides": [{"slide_id": "s1", "title": "patched"}]},
        slide_manifest=[{"slide_id": "s1", "content_hash": "h2"}],
        dirty_slide_ids=["s1"],
    )
    try:
        node = NodeRegistry.create("deck_visual_patch")
        assert node is not None
        with (
            patch.object(
                OfficeHttpAdapter,
                "render_preview",
                new_callable=AsyncMock,
                return_value={"renders": [{"slide_id": "s1", "render_sha256": "new"}]},
            ) as render,
            patch.object(
                StudioHttpAdapter, "run_visual_qa", new_callable=AsyncMock, return_value=({"overall_score": 0.95}, 5)
            ) as visual_qa,
            patch.object(
                HarnessLocalAdapter,
                "eval_visual",
                new_callable=AsyncMock,
                return_value=VisualGateResult(passed=True, visual_score=0.95),
            ),
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-render-review"})
        assert result.status.value == "success"
        assert result.data["deck_state"]["state"] == "DELIVERED"
        render.assert_awaited_once()
        visual_qa.assert_awaited_once()
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_trace_id_survives_active_run_recovery(tmp_path):
    from fusion_cowork.engine.run_persistence import RunStateStore
    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.server.web_api import RunRegistry

    workflow = {"nodes": {"n1": {"name": "demo_contract", "config": {"params": {}}}}, "edges": []}
    store = RunStateStore(tmp_path / "active-trace.db")
    store.save(
        {
            "run_id": "r-active-trace",
            "workflow_id": "wf-active-trace",
            "workflow_name": "active trace",
            "status": "paused",
            "workflow_def": workflow,
            "steps": [],
            "trace_id": "active.Trace_823",
        },
        paused_reason="manual",
    )
    registry = RunRegistry(WorkflowEngine(), run_store=store)
    try:
        with patch.object(RunRegistry, "_execute", new_callable=AsyncMock) as execute:
            assert await registry.recover_persisted() == 1
            assert registry.get("r-active-trace")["trace_id"] == "active.Trace_823"
            assert store.load_active()[0]["trace_id"] == "active.Trace_823"
            execute.assert_awaited_once()
            _, kwargs = execute.call_args
            assert kwargs["start_paused"] is True
            assert kwargs["resume_steps"] == []
    finally:
        task = registry._tasks.get("r-active-trace")
        if task is not None:
            task.cancel()
        store.close()


@pytest.mark.asyncio
async def test_deliver_replays_best_ast_when_hwm_differs(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import BestRevision, DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.engine.workspace import run_workspace_var
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    best_ast = {"slides": [{"slide_id": "s1", "title": "best"}]}
    state = DeckJobState(
        job_id="j-deliver",
        user_prompt="make deck",
        state=JobState.DELIVERED_DEGRADED,
        deck_schema={"slides": []},
        current_ast={"slides": [{"slide_id": "s1", "title": "worse"}]},
        deck_id="d1",
        current_revision=4,
        current_pptx_uri="office://d1/4",
        best_revision=BestRevision(revision=2, pptx_uri="office://d1/2", harness_score=0.8, ast=best_ast),
    )
    captured = {}
    workspace = tmp_path / "workspaces" / "r-deliver"
    token = run_workspace_var.set(str(workspace))

    async def download(self, deck_id, revision=None):
        captured["deck_id"] = deck_id
        captured["revision"] = revision
        return b"PK\x03\x04fake-pptx"

    async def fail_patch(*args, **kwargs):
        raise AssertionError("direct HWM revision download must not rewrite the deck")

    try:
        node = NodeRegistry.create("deck_deliver")
        assert node is not None
        with (
            patch.object(OfficeHttpAdapter, "download_artifact", new=download),
            patch.object(OfficeHttpAdapter, "patch_slide", new=fail_patch),
        ):
            result = await node.execute(
                {"deck_state": state.model_dump(mode="json"), "run_id": "r-deliver", "task_title": "Quarterly / Deck"}
            )
        assert result.status.value == "success"
        assert captured == {"deck_id": "d1", "revision": 2}
        path = result.data["file_path"]
        assert path.endswith("artifacts/Quarterly - Deck.pptx")
        assert (workspace / "artifacts" / "Quarterly - Deck.pptx").read_bytes() == b"PK\x03\x04fake-pptx"
        assert result.data["delivered"] is True
        assert result.data["revision"] == 2
    finally:
        run_workspace_var.reset(token)
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deliver_restores_pruned_best_revision_with_supported_slide_ops(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import BestRevision, DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.engine.workspace import run_workspace_var
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    best_ast = {"slides": [{"slide_id": "s1", "title": "best"}]}
    state = DeckJobState(
        job_id="j-restore",
        user_prompt="make deck",
        state=JobState.DELIVERED_DEGRADED,
        deck_schema={"slides": []},
        current_ast={"slides": [{"slide_id": "s1", "title": "worse"}]},
        deck_id="d1",
        current_revision=8,
        current_pptx_uri="office://d1/8",
        best_revision=BestRevision(revision=2, pptx_uri="office://d1/2", harness_score=0.8, ast=best_ast),
    )
    captured = {}

    async def download(self, deck_id, revision=None):
        if revision == 2:
            raise httpx.HTTPStatusError(
                "pruned", request=httpx.Request("GET", "http://office.test"), response=httpx.Response(404)
            )
        return b"PK\x03\x04restored-pptx"

    async def restore(self, job_id, deck_id, expected_revision, operations, **kwargs):
        captured.update(job_id=job_id, deck_id=deck_id, expected_revision=expected_revision, operations=operations)
        return {"new_revision": 9, "artifact": {"pptx_uri": "office://d1/9"}, "diagnostics": []}

    token = run_workspace_var.set(str(tmp_path / "workspaces" / "r-restore"))
    try:
        node = NodeRegistry.create("deck_deliver")
        assert node is not None
        with (
            patch.object(OfficeHttpAdapter, "download_artifact", new=download),
            patch.object(OfficeHttpAdapter, "patch_slide", new=restore),
        ):
            result = await node.execute(
                {"deck_state": state.model_dump(mode="json"), "run_id": "r-restore", "task_title": "Deck"}
            )
        assert result.status.value == "success"
        assert captured["expected_revision"] == 8
        assert captured["operations"][0] == {
            "op": "replace_slide",
            "slide_id": "s1",
            "slide": {"slide_id": "s1", "title": "best"},
        }
        assert captured["operations"][-1] == {"op": "reorder_slides", "slide_ids": ["s1"]}
        assert result.data["revision"] == 9
        assert "L3_ROLLED_BACK_TO_HWM" in result.data["deck_state"]["degradation_flags"]
    finally:
        run_workspace_var.reset(token)
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deliver_failed_safe_writes_fallback_and_fails_visibly(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.engine.workspace import run_workspace_var
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(job_id="j-failed", user_prompt="make deck", state=JobState.FAILED_SAFE)
    token = run_workspace_var.set(str(tmp_path / "workspaces" / "r-failed"))
    try:
        node = NodeRegistry.create("deck_deliver")
        assert node is not None
        result = await node.execute(
            {"deck_state": state.model_dump(mode="json"), "run_id": "r-failed", "task_title": "Deck"}
        )
        assert result.status.value == "failed"
        assert result.data["delivered"] is False
        assert result.data["file_path"].endswith("artifacts/Deck.md")
        assert "safe fallback dossier" in result.data["fallback_markdown"]
    finally:
        run_workspace_var.reset(token)
        NodeRegistry.restore(snap)


@pytest.fixture
def runs_client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-823")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app)


@pytest.mark.parametrize("header", [None, "bad trace!!"])
def test_runs_create_generates_safe_trace_id(runs_client, header):
    headers = {"Authorization": "Bearer test-key-823"}
    if header is not None:
        headers["x-trace-id"] = header
    response = runs_client.post("/api/runs", json={"workflow": {"nodes": [], "edges": []}}, headers=headers)
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    detail = runs_client.get(f"/api/runs/{run_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    trace_id = detail.json()["trace_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", trace_id)
    assert trace_id != header


def test_runs_create_propagates_valid_trace_to_first_node(runs_client):
    headers = {"Authorization": "Bearer test-key-823", "x-trace-id": "site.Trace_823-1"}
    workflow = {
        "name": "trace-probe",
        "nodes": [{"id": "n1", "name": "python_repl", "config": {"code": "result = inputs.get('trace_id', '')"}}],
        "edges": [],
    }
    response = runs_client.post("/api/runs", json={"workflow": workflow, "memory": False}, headers=headers)
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    for _ in range(100):
        detail = runs_client.get(f"/api/runs/{run_id}", headers=headers).json()
        if detail.get("status") not in ("queued", "running"):
            break
    assert detail["trace_id"] == "site.Trace_823-1"
    steps = detail["steps"]
    assert steps[0]["input_data"]["trace_id"] == "site.Trace_823-1"
    assert response.json()["trace_id"] == "site.Trace_823-1"


def test_trace_id_survives_terminal_summary_restart(runs_client, tmp_path):
    from fusion_cowork.engine.run_persistence import RunStateStore
    from fusion_cowork.server.web_api import RunRegistry

    store = RunStateStore(tmp_path / "restart" / "run_states.db")
    trace_id = "restart.Trace_823-1"
    record = {
        "run_id": "run_trace_restart",
        "workflow_id": "wf_trace",
        "workflow_name": "trace workflow",
        "source": "fusion-site-office",
        "labels": {},
        "status": "completed",
        "error": None,
        "steps": [],
        "created_at": 1.0,
        "started_at": 1.0,
        "finished_at": 2.0,
        "space_id": "",
        "trace_id": trace_id,
    }
    store.save_summary(record)
    restarted = RunRegistry(None, run_store=store)
    assert restarted.get("run_trace_restart")["trace_id"] == trace_id


def test_seed_registers_office_research_deck(tmp_path):
    from fusion_cowork.server.web_api import WorkflowDefStore, _seed_template_workflows

    store = WorkflowDefStore(root=tmp_path)
    seeded = _seed_template_workflows(store)
    assert "office_research_deck" in seeded
    assert "office-research-deck" in seeded
    rec = store.get("office_research_deck")
    assert rec is not None
    assert rec["source"] == "template_seed"
    assert list(rec["workflow"]["nodes"]) == [
        "triage",
        "research",
        "gate_research",
        "plan_compile",
        "gate_static",
        "static_patch",
        "visual_patch",
        "gate_visual",
        "verify_objective",
        "deliver",
    ]
    assert rec["workflow"]["nodes"]["research"]["config"]["skip_if"] == [
        {"source": "triage", "path": "route_mode", "equals": "direct_authoring"}
    ]
    assert rec["workflow"]["nodes"]["gate_research"]["config"]["skip_if"] == {
        "any": [
            {"source": "triage", "path": "route_mode", "equals": "direct_authoring"},
            {"source": "research", "path": "deck_state.state", "equals": "FAILED_SAFE"},
        ]
    }


def test_template_substitutes_gates_human_param():
    from fusion_cowork.templates import TemplateManager

    tm = TemplateManager()
    wf = tm.template_to_workflow(
        "office_research_deck",
        param_values={"gates_human": True, "task_prompt": "p"},
    )
    assert wf is not None
    gate_nodes = [n for n in wf.nodes.values() if n.name == "approval_gate"]
    assert len(gate_nodes) == 3
    for n in gate_nodes:
        assert n.config.params["require_review"] is True


@pytest.mark.parametrize(
    ("deck_state", "expected_status"),
    [
        (
            {
                "job_id": "j",
                "user_prompt": "p",
                "state": "DELIVERED",
                "deck_id": "d",
                "best_revision": {"revision": 1, "pptx_uri": "/tmp/d_r1.pptx", "harness_score": 0.9},
            },
            "success",
        ),
        (
            {
                "job_id": "j",
                "user_prompt": "p",
                "state": "DELIVERED_DEGRADED",
                "deck_id": "d",
                "best_revision": {"revision": 2, "pptx_uri": "/tmp/d_r2.pptx", "harness_score": 0.5},
            },
            "success",
        ),
        (
            {"job_id": "j", "user_prompt": "p", "state": "FAILED_SAFE"},
            "failed",
        ),
    ],
)
@pytest.mark.asyncio
async def test_verify_deck_artifact_policy(deck_state, expected_status):
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    node = NodeRegistry.create("verify_objective")
    assert node is not None
    node.config.params = {
        "objective": "Deliver a real PPTX or fail safely",
        "strategy": "deck_artifact",
        "rubric": ["pptx_exists"],
    }
    result = await node.execute({"deck_state": deck_state})
    assert result.status.value == expected_status
    if expected_status == "failed":
        assert result.data["passed"] is False


@pytest.mark.parametrize(
    ("route_mode", "research_skipped", "expected_dossier"),
    [
        ("direct_authoring", True, None),
        ("deep_research", False, {"sections": [{"title": "latest", "content": "research result"}]}),
    ],
)
@pytest.mark.asyncio
async def test_template_routes_deck_state_through_requested_path(
    monkeypatch, tmp_path, route_mode, research_skipped, expected_dossier
):
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import BestRevision, DeckJobState, JobState
    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.nodes import import_all_nodes
    from fusion_cowork.nodes.deck._base import DeckPhaseNode
    from fusion_cowork.nodes.deck.deliver_node import DeckDeliverNode
    from fusion_cowork.templates import TemplateManager

    import_all_nodes()
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    captured = {}

    async def execute_phase(self, inputs, allowed_states):
        state = DeckJobState(**inputs["deck_state"])
        captured[self.name] = state.model_dump(mode="json")
        if self.name == "deck_research":
            state.research_dossier = expected_dossier
            state.state = JobState.PLANNING_AST
        elif self.name == "deck_plan_compile":
            state.state = JobState.GATE_STATIC
            state.deck_id = "d-route"
            state.current_revision = 1
            state.current_pptx_uri = "/tmp/d-route.pptx"
            state.best_revision = BestRevision(revision=1, pptx_uri="/tmp/d-route.pptx", harness_score=1.0)
        elif self.name == "deck_static_patch":
            state.state = JobState.RENDERING_PREVIEW
        elif self.name == "deck_visual_patch":
            state.state = JobState.DELIVERED
        return NodeResult(status=NodeStatus.SUCCESS, data={"deck_state": state.model_dump(mode="json")})

    async def deliver(self, inputs):
        captured["deliver"] = inputs["deck_state"]
        return NodeResult(status=NodeStatus.SUCCESS, data={"delivered": True, "deck_state": inputs["deck_state"]})

    workflow = TemplateManager().template_to_workflow(
        "office_research_deck",
        param_values={
            "route_mode": route_mode,
            "task_prompt": "route test",
            "task_title": "Route test",
            "gates_human": False,
            "trace_id": "route.Trace_823",
        },
    )
    assert workflow is not None
    with (
        patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"slides": []}),
        patch.object(DeckPhaseNode, "_execute_phase", new=execute_phase),
        patch.object(DeckDeliverNode, "execute", new=deliver),
    ):
        execution = await WorkflowEngine().execute(workflow, execution_id="route-823")

    steps = {step.node_id: step for step in execution.steps}
    assert execution.status.value == "success"
    assert (steps["research"].status.value == "skipped") is research_skipped
    assert (steps["gate_research"].status.value == "skipped") is research_skipped
    assert captured["deck_plan_compile"]["research_dossier"] == expected_dossier
    if research_skipped:
        assert captured["deck_plan_compile"]["job_id"] == steps["triage"].output_data["deck_state"]["job_id"]
        assert captured["deck_plan_compile"]["trace_id"] == "route.Trace_823"
    assert captured["deliver"]["deck_id"] == "d-route"


def test_e2e_site_dispatch_delivers_downloadable_pptx_after_three_approvals(monkeypatch, tmp_path):
    import io
    import time

    from fastapi.testclient import TestClient
    from pptx import Presentation

    from fusion_cowork.deck_pipeline.adapters import office_http
    from fusion_cowork.server import web_api

    output = io.BytesIO()
    presentation = Presentation()
    presentation.slides.add_slide(presentation.slide_layouts[0])
    presentation.save(output)
    pptx_bytes = output.getvalue()
    office_requests = []
    research_citations = [f"https://example.test/evidence-{index}" for index in range(5)]
    research_dossier = {
        "facets_required": 5,
        "facets_satisfied": 5,
        "citations": research_citations,
        "inline_refs": research_citations,
        "quant_metrics": 3,
        "sections": [{"title": "Evidence", "content": "Measured result"}],
    }
    deck_ast = {"slides": [{"slide_id": "s1", "layout": "title", "content": {"title": "Evidence"}}]}
    visual_report = {
        "slide_assessments": [
            {
                "slide_id": "s1",
                "issues": [],
                "overall": 4.8,
                "v_readability": 4.8,
                "v_hierarchy": 4.8,
                "v_alignment": 4.8,
                "v_density": 4.8,
            }
        ]
    }

    async def upstream(request):
        path = request.url.path
        if path.startswith("/v1/decks/"):
            office_requests.append(request)
        if path == "/v1/decks/schema":
            return httpx.Response(200, json={"slides": [], "theme": "tech_dark"})
        if path == "/v1/decks/compile":
            return httpx.Response(
                200,
                json={
                    "deck_id": "deck-e2e-823",
                    "revision": 1,
                    "page_count": 1,
                    "artifact": {"pptx_uri": "/srv/decks/deck-e2e-823_r1.pptx"},
                    "slide_manifest": [{"slide_id": "s1", "content_hash": "h1"}],
                    "diagnostics": [],
                },
            )
        if path == "/v1/decks/deck-e2e-823/preview":
            return httpx.Response(
                200,
                json={
                    "renders": [
                        {
                            "slide_id": "s1",
                            "telemetry": {
                                "estimated_overlap_pairs": 0,
                                "margin_violation": False,
                                "min_rendered_font_pt": 18,
                                "whitespace_ratio": 0.4,
                            },
                            "vlm": visual_report["slide_assessments"][0],
                            "image_uri": "/v1/decks/deck-e2e-823/preview/r1/dpi150/p1.png",
                        }
                    ]
                },
            )
        if path == "/v1/decks/deck-e2e-823/preview/r1/dpi150/p1.png":
            import base64

            return httpx.Response(
                200,
                content=base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
                ),
                headers={"content-type": "image/png"},
            )
        if path.startswith("/v1/roles/runs/run-"):
            tail = path[len("/v1/roles/runs/run-") :]
            role = tail[: -len("/result")] if tail.endswith("/result") else tail
            role_results = {
                "researcher": {"dossier": research_dossier, "total_tokens": 23},
                "editor": {"deck": deck_ast, "total_tokens": 23},
                "patch": {"operations": [], "total_tokens": 23},
                "visual-qa": {
                    "slide_assessments": visual_report["slide_assessments"],
                    "total_tokens": 23,
                },
            }
            if tail.endswith("/result"):
                return httpx.Response(
                    200,
                    json={
                        "run_id": f"run-{role}",
                        "role": role,
                        "status": "completed",
                        "trace_id": request.headers.get("x-trace-id", ""),
                        "result": role_results[role],
                        "error": None,
                    },
                )
            return httpx.Response(200, json={"run_id": f"run-{role}", "role": role, "status": "completed"})
        if path.startswith("/v1/roles/") and path.endswith("/runs") and request.method == "POST":
            role = path[len("/v1/roles/") : -len("/runs")]
            body = _json.loads(request.content)
            if role == "researcher":
                assert body.get("prompt"), body
            return httpx.Response(
                202,
                json={
                    "run_id": f"run-{role}",
                    "role": role,
                    "status": "pending",
                    "trace_id": request.headers.get("x-trace-id", ""),
                },
            )
        if path == "/v1/decks/deck-e2e-823/artifact":
            assert request.url.params["revision"] == "1"
            return httpx.Response(
                200,
                content=pptx_bytes,
                headers={"content-type": "application/vnd.openxmlformats-officedocument.presentationml.presentation"},
            )
        if path.endswith("/chat/completions"):
            payload = _json.loads(request.content)
            system = payload["messages"][0]["content"]
            if "research agent" in system:
                content = research_dossier
            elif "presentation editor agent" in system:
                content = deck_ast
            elif "visual QA agent" in system:
                content = visual_report
            else:
                raise AssertionError(f"unexpected LLM request: {system[:100]}")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": _json.dumps(content)}}],
                    "usage": {"completion_tokens": 11, "total_tokens": 23},
                },
            )
        return httpx.Response(404, json={"detail": f"unexpected upstream path {path}"})

    real_async_client = httpx.AsyncClient
    transport = httpx.MockTransport(upstream)

    def mocked_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        kwargs.setdefault("base_url", "http://upstream.test")
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(office_http.httpx, "AsyncClient", mocked_async_client)
    from fusion_cowork.ai.mlx_client import FusionMLXClient

    def studio_transport(self):
        return real_async_client(base_url=self.base_url, transport=transport)

    monkeypatch.setattr(FusionMLXClient, "_core_client", studio_transport)
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-823")
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "web"))
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "1")
    monkeypatch.delenv("FUSION_COWORK_HITL_PAUSE", raising=False)
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    headers = {"Authorization": "Bearer test-key-823", "x-trace-id": "site.Trace_823-e2e"}
    with TestClient(app) as client:
        response = client.post(
            "/api/runs",
            headers=headers,
            json={
                "workflow_id": "office_research_deck",
                "params": {
                    "task_title": "Evidence deck",
                    "task_prompt": "Deep research X and create a PPT",
                    "gates_human": True,
                },
                "inputs": {"request": "Deep research X and create a PPT"},
                "source": "fusion-site-office",
                "labels": {"kind": "office_research_deck"},
            },
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        assert response.json()["trace_id"] == "site.Trace_823-e2e"
        approved_nodes = []
        deadline = time.monotonic() + 30
        detail = {}
        while time.monotonic() < deadline:
            detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
            pending = client.get("/api/permissions/pending", headers=headers).json()["approvals"]
            pending = [item for item in pending if item.get("execution_id") == run_id]
            if pending:
                assert len(pending) == 1, pending
                approved_nodes.append(pending[0]["node_id"])
                confirm = client.post(
                    f"/api/permissions/pending/{pending[0]['action_id']}/confirm",
                    headers=headers,
                    json={"approved": True, "once": True},
                )
                assert confirm.status_code == 200, confirm.text
            elif detail.get("status") not in ("queued", "running", "paused"):
                break
            time.sleep(0.02)
        assert detail["status"] == "success", detail
        assert approved_nodes == ["gate_research", "gate_static", "gate_visual"], detail
        assert detail["trace_id"] == "site.Trace_823-e2e"
        assert detail["source"] == "fusion-site-office"
        assert detail["labels"] == {"kind": "office_research_deck"}
        artifacts = client.get(f"/api/runs/{run_id}/artifacts", headers=headers).json()["artifacts"]
        pptx_artifacts = [item for item in artifacts if item["name"].endswith(".pptx")]
        assert len(pptx_artifacts) == 1, artifacts
        assert pptx_artifacts[0]["size"] > 0
        download = client.get(
            f"/api/runs/{run_id}/artifacts/{pptx_artifacts[0]['artifact_id']}/content", headers=headers
        )
        assert download.status_code == 200, download.text
        assert download.content == pptx_bytes
        assert len(Presentation(io.BytesIO(download.content)).slides) == 1
        assert client.get(f"/api/runs/{run_id}/artifacts/other:path/content", headers=headers).status_code == 404
        steps = {step["node_id"]: step for step in detail["steps"]}
        assert steps["verify_objective"]["output_data"]["passed"] is True
        assert steps["deliver"]["output_data"]["delivered"] is True
    assert office_requests
    assert {request.headers.get("x-trace-id") for request in office_requests} == {"site.Trace_823-e2e"}


@pytest.mark.asyncio
async def test_direct_authoring_keeps_static_and_visual_human_gates(monkeypatch, tmp_path):
    import time

    from fastapi.testclient import TestClient

    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import BestRevision, DeckJobState, JobState
    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.nodes.deck._base import DeckPhaseNode
    from fusion_cowork.nodes.deck.deliver_node import DeckDeliverNode
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-823")
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "web"))
    monkeypatch.delenv("FUSION_COWORK_HITL_PAUSE", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    phase_nodes = []

    async def execute_phase(self, inputs, allowed_states):
        phase_nodes.append(self.name)
        state = DeckJobState(**inputs["deck_state"])
        if self.name == "deck_research":
            raise AssertionError("direct authoring must skip research")
        if self.name == "deck_plan_compile":
            state.state = JobState.GATE_STATIC
            state.deck_id = "direct-823"
            state.best_revision = BestRevision(revision=1, pptx_uri="/tmp/direct-823.pptx", harness_score=1.0)
        elif self.name == "deck_static_patch":
            state.state = JobState.RENDERING_PREVIEW
        elif self.name == "deck_visual_patch":
            state.state = JobState.DELIVERED
        return NodeResult(status=NodeStatus.SUCCESS, data={"deck_state": state.model_dump(mode="json")})

    async def deliver(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"delivered": True, "deck_state": inputs["deck_state"]})

    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    headers = {"Authorization": "Bearer test-key-823"}
    with (
        patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"slides": []}),
        patch.object(DeckPhaseNode, "_execute_phase", new=execute_phase),
        patch.object(DeckDeliverNode, "execute", new=deliver),
        TestClient(app) as client,
    ):
        response = client.post(
            "/api/runs",
            headers=headers,
            json={
                "workflow_id": "office_research_deck",
                "params": {
                    "task_prompt": "Create one title slide",
                    "route_mode": "direct_authoring",
                    "gates_human": True,
                },
                "source": "fusion-site-office",
            },
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        approved_nodes = []
        detail = {}
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
            pending = client.get("/api/permissions/pending", headers=headers).json()["approvals"]
            pending = [item for item in pending if item.get("execution_id") == run_id]
            if pending:
                assert len(pending) == 1, pending
                approved_nodes.append(pending[0]["node_id"])
                confirm = client.post(
                    f"/api/permissions/pending/{pending[0]['action_id']}/confirm",
                    headers=headers,
                    json={"approved": True, "once": True},
                )
                assert confirm.status_code == 200, confirm.text
            elif detail.get("status") not in ("queued", "running", "paused"):
                break
            time.sleep(0.02)
        assert detail["status"] == "success", detail
        assert approved_nodes == ["gate_static", "gate_visual"], detail
        steps = {step["node_id"]: step for step in detail["steps"]}
        assert steps["research"]["status"] == "skipped"
        assert steps["gate_research"]["status"] == "skipped"
        assert steps["gate_static"]["status"] == "success"
        assert steps["gate_visual"]["status"] == "success"
        assert "deck_research" not in phase_nodes


def test_site_gate_rejection_fails_run_and_surfaces_comment(monkeypatch, tmp_path):
    import time

    from fastapi.testclient import TestClient

    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import BestRevision, DeckJobState, JobState
    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.nodes.deck._base import DeckPhaseNode
    from fusion_cowork.nodes.deck.deliver_node import DeckDeliverNode
    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "test-key-823")
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "web"))
    monkeypatch.delenv("FUSION_COWORK_HITL_PAUSE", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")

    async def execute_phase(self, inputs, allowed_states):
        state = DeckJobState(**inputs["deck_state"])
        if self.name == "deck_research":
            state.state = JobState.PLANNING_AST
        elif self.name == "deck_plan_compile":
            state.state = JobState.GATE_STATIC
            state.deck_id = "reject-823"
            state.best_revision = BestRevision(revision=1, pptx_uri="/tmp/reject-823.pptx", harness_score=1.0)
        else:
            raise AssertionError(f"phase must not run after rejection: {self.name}")
        return NodeResult(status=NodeStatus.SUCCESS, data={"deck_state": state.model_dump(mode="json")})

    async def deliver(self, inputs):
        raise AssertionError("delivery must not run after rejection")

    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    headers = {"Authorization": "Bearer test-key-823"}
    with (
        patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"slides": []}),
        patch.object(DeckPhaseNode, "_execute_phase", new=execute_phase),
        patch.object(DeckDeliverNode, "execute", new=deliver),
        TestClient(app) as client,
    ):
        response = client.post(
            "/api/runs",
            headers=headers,
            json={
                "workflow_id": "office_research_deck",
                "params": {"task_prompt": "Research deck for rejection", "gates_human": True},
                "source": "fusion-site-office",
            },
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        comment = "Research lacks primary evidence"
        detail = {}
        deadline = time.monotonic() + 20
        rejected = False
        while time.monotonic() < deadline:
            detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
            pending = client.get("/api/permissions/pending", headers=headers).json()["approvals"]
            pending = [item for item in pending if item.get("execution_id") == run_id]
            if pending:
                assert len(pending) == 1, pending
                assert pending[0]["node_id"] == "gate_research"
                confirm = client.post(
                    f"/api/permissions/pending/{pending[0]['action_id']}/confirm",
                    headers=headers,
                    json={"approved": False, "once": True, "comment": comment},
                )
                assert confirm.status_code == 200, confirm.text
                rejected = True
            elif rejected and detail.get("status") not in ("queued", "running", "paused"):
                break
            time.sleep(0.02)
        assert rejected
        assert detail["status"] == "failed", detail
        assert comment in str(detail.get("error") or ""), detail
        assert detail["terminal_class"] == "task_failed"
        assert detail["delivered"] is False
        steps = {step["node_id"]: step for step in detail["steps"]}
        assert steps["gate_research"]["status"] == "denied"
        assert comment in str(steps["gate_research"].get("error") or "")
        assert "deliver" not in steps


@pytest.mark.asyncio
async def test_template_failed_safe_delivers_fallback_artifact_and_fails_run(monkeypatch, tmp_path):
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.engine.workflow import WorkflowEngine
    from fusion_cowork.nodes import import_all_nodes
    from fusion_cowork.nodes.deck._base import DeckPhaseNode
    from fusion_cowork.server.web_api import _collect_artifacts
    from fusion_cowork.templates import TemplateManager

    import_all_nodes()
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "1")

    async def execute_phase(self, inputs, allowed_states):
        state = DeckJobState(**inputs["deck_state"])
        if self.name == "deck_research":
            state.state = JobState.PLANNING_AST
        elif self.name == "deck_plan_compile":
            state.state = JobState.FAILED_SAFE
            state.degradation_flags.append("L4_EDITOR_INVALID_AST")
        else:
            raise AssertionError(f"unexpected phase after FAILED_SAFE: {self.name}")
        return NodeResult(status=NodeStatus.SUCCESS, data={"deck_state": state.model_dump(mode="json")})

    workflow = TemplateManager().template_to_workflow(
        "office_research_deck",
        param_values={
            "task_prompt": "force safe failure",
            "task_title": "Safe failure",
            "gates_human": False,
            "trace_id": "failed.Trace_823",
        },
    )
    with (
        patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"slides": []}),
        patch.object(DeckPhaseNode, "_execute_phase", new=execute_phase),
    ):
        execution = await WorkflowEngine().execute(workflow, execution_id="failed-safe-823")
    steps = {step.node_id: step for step in execution.steps}
    assert execution.status.value == "failed"
    assert steps["verify_objective"].output_data["passed"] is False
    assert steps["deliver"].status.value == "failed"
    fallback = steps["deliver"].output_data["fallback_markdown"]
    assert "L4_EDITOR_INVALID_AST" in fallback
    artifacts = _collect_artifacts(execution.steps)
    assert any(item["name"].endswith(".md") and item["size"] > 0 for item in artifacts)


@pytest.mark.asyncio
async def test_visual_patch_handles_static_repatch_before_terminal_state(monkeypatch, tmp_path):
    from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.nodes.deck.visual_patch_node import DeckVisualPatchNode

    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    states = iter((JobState.PATCHING_STATIC, JobState.DELIVERED_DEGRADED))
    seen = []

    async def gate_static(self, state):
        seen.append(state.state)
        return next(states)

    async def patch_static(self, state):
        seen.append(state.state)
        return JobState.GATE_STATIC

    state = DeckJobState(job_id="visual-static-823", user_prompt="p", state=JobState.GATE_STATIC)
    node = DeckVisualPatchNode()
    with (
        patch.object(DeckOrchestrator, "_on_gate_static", new=gate_static),
        patch.object(DeckOrchestrator, "_on_patching_static", new=patch_static),
    ):
        result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "visual-static-823"})
    assert result.status.value == "success"
    assert result.data["deck_state"]["state"] == "DELIVERED_DEGRADED"
    assert seen == [JobState.GATE_STATIC, JobState.PATCHING_STATIC, JobState.GATE_STATIC]


@pytest.mark.asyncio
async def test_deliver_rejects_missing_and_malformed_deck_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("deck_deliver")
        assert node is not None
        missing = await node.execute({"run_id": "r-missing"})
        assert missing.status.value == "failed"
        assert missing.error == "deck_state is required"
        malformed = await node.execute({"deck_state": "not-a-dict", "run_id": "r-malformed"})
        assert malformed.status.value == "failed"
        assert malformed.error == "deck_state is required"
        broken = await node.execute({"deck_state": {"job_id": 1}, "run_id": "r-broken"})
        assert broken.status.value == "failed"
        assert broken.error.startswith("invalid deck_state:")
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deck_triage_requires_task_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("deck_triage")
        assert node is not None
        result = await node.execute({"run_id": "r-no-prompt"})
        assert result.status.value == "failed"
        assert result.error == "task_prompt is required"
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deck_triage_coerces_string_gates_human(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("deck_triage")
        assert node is not None
        with patch.object(OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"slides": []}):
            on = await node.execute({"task_prompt": "p", "gates_human": "true"})
            off = await node.execute({"task_prompt": "p", "gates_human": "false"})
        assert on.data["deck_state"]["gates_human"] is True
        assert off.data["deck_state"]["gates_human"] is False
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deliver_rejects_non_pptx_artifact_bytes(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import BestRevision, DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.engine.workspace import run_workspace_var
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-bad-bytes",
        user_prompt="make deck",
        state=JobState.DELIVERED,
        deck_schema={"slides": []},
        deck_id="d-bad",
        current_revision=1,
        current_pptx_uri="office://d-bad/1",
        best_revision=BestRevision(revision=1, pptx_uri="office://d-bad/1", harness_score=1.0),
    )
    token = run_workspace_var.set(str(tmp_path / "workspaces" / "r-bad-bytes"))
    try:
        node = NodeRegistry.create("deck_deliver")
        assert node is not None
        with patch.object(OfficeHttpAdapter, "download_artifact", new_callable=AsyncMock, return_value=b"not-a-zip"):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-bad-bytes"})
        assert result.status.value == "failed"
        assert "not a PPTX zip package" in result.error
        assert result.data["delivered"] is False
    finally:
        run_workspace_var.reset(token)
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_office_adapter_maps_409_and_503_errors():
    import httpx as _httpx

    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.state import RenderPoolUnavailableError, RevisionMismatchError

    def conflict_handler(request):
        if request.method == "PATCH":
            return _httpx.Response(
                409,
                json={"latest_revision": 7, "slide_manifest": [{"slide_id": "s1", "content_hash": "h7"}]},
            )
        return _httpx.Response(503, text="render pool busy")

    adapter = OfficeHttpAdapter(base_url="http://office.test")
    adapter._client = _httpx.AsyncClient(transport=_httpx.MockTransport(conflict_handler))
    with pytest.raises(RevisionMismatchError) as conflict:
        await adapter.patch_slide("j1", "d1", expected_revision=3, operations=[])
    assert conflict.value.latest_revision == 7
    assert conflict.value.slide_manifest == [{"slide_id": "s1", "content_hash": "h7"}]
    with pytest.raises(RenderPoolUnavailableError):
        await adapter.render_preview("j1", "d1", 3, ["s1"])
    await adapter._client.aclose()


def test_orchestrator_rejects_unsupported_ast_op():
    from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator

    ast = {"slides": [{"slide_id": "s1", "title": "a"}]}
    with pytest.raises(ValueError, match="unsupported deck AST patch op"):
        DeckOrchestrator.apply_ast_operations(ast, [{"op": "replace_ast", "ast": {}}])


def test_merge_dossier_ignores_malformed_citations():
    from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator

    merged = DeckOrchestrator._merge_dossier(
        None,
        {
            "sections": [],
            "citations": [None, 123, "   ", {"url": "https://ok.test/a"}, {"title": "no url"}],
        },
    )
    kept = merged["citations"]
    assert len(kept) == 2
    assert kept[0]["url"] == "https://ok.test/a"
    assert kept[1]["ref_id"].startswith("citation-")


@pytest.mark.asyncio
async def test_static_patch_resume_does_not_recompile_deck(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    from fusion_cowork.deck_pipeline.ports import StaticGateResult
    from fusion_cowork.deck_pipeline.state import DeckJobState, JobState
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    state = DeckJobState(
        job_id="j-resume-static",
        user_prompt="make deck",
        state=JobState.GATE_STATIC,
        deck_schema={"slides": []},
        current_ast={"slides": [{"slide_id": "s1", "title": "v1"}]},
        deck_id="d-resume",
        current_revision=3,
        current_pptx_uri="office://d-resume/3",
        slide_manifest=[{"slide_id": "s1", "content_hash": "h3"}],
        last_diagnostics=[{"severity": "error", "slide_id": "s1", "code": "E_OVERFLOW"}],
        dirty_slide_ids=["s1"],
    )
    try:
        node = NodeRegistry.create("deck_static_patch")
        assert node is not None
        with (
            patch.object(OfficeHttpAdapter, "compile_deck", new_callable=AsyncMock) as compile_deck,
            patch.object(
                HarnessLocalAdapter,
                "eval_static",
                new_callable=AsyncMock,
                side_effect=[
                    StaticGateResult(passed=False, static_score=0.2, blocking_slide_ids=["s1"]),
                    StaticGateResult(passed=True, static_score=0.9),
                ],
            ),
            patch.object(
                StudioHttpAdapter,
                "generate_slide_patches",
                new_callable=AsyncMock,
                return_value=([{"op": "replace_slide", "slide_id": "s1", "slide": {"slide_id": "s1"}}], 5),
            ),
            patch.object(
                OfficeHttpAdapter,
                "patch_slide",
                new_callable=AsyncMock,
                return_value={"new_revision": 4, "artifact": {}, "diagnostics": [], "previews": []},
            ),
            patch.object(OfficeHttpAdapter, "get_manifest", new_callable=AsyncMock, return_value=(4, [])),
            patch.object(
                OfficeHttpAdapter,
                "render_preview",
                new_callable=AsyncMock,
                return_value={"renders": [{"slide_id": "s1"}]},
            ),
        ):
            result = await node.execute({"deck_state": state.model_dump(mode="json"), "run_id": "r-resume-static"})
        assert result.status.value == "success"
        compile_deck.assert_not_awaited()
        assert result.data["deck_state"]["current_revision"] == 4
        assert result.data["deck_state"]["state"] == "VISUAL_REVIEW"
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_verify_deck_artifact_rejects_malformed_best_revision():
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("verify_objective")
        assert node is not None
        node.config.params = {
            "objective": "Deliver a real PPTX",
            "strategy": "deck_artifact",
            "rubric": ["pptx_exists"],
        }
        best_not_dict = await node.execute(
            {
                "deck_state": {
                    "job_id": "j",
                    "user_prompt": "p",
                    "state": "DELIVERED",
                    "deck_id": "d",
                    "best_revision": "office://d/1",
                }
            }
        )
        assert best_not_dict.status.value == "failed"
        assert best_not_dict.data["passed"] is False
        missing_deck_id = await node.execute(
            {
                "deck_state": {
                    "job_id": "j",
                    "user_prompt": "p",
                    "state": "DELIVERED",
                    "best_revision": {"revision": 1, "pptx_uri": "office://d/1"},
                }
            }
        )
        assert missing_deck_id.status.value == "failed"
        assert missing_deck_id.data["passed"] is False
    finally:
        NodeRegistry.restore(snap)


async def test_studio_adapter_env_config_resolution(monkeypatch):
    # issue #906: model selection moved studio-side; the adapter resolves the
    # studio base URL, api key and role timeout from env with safe defaults.
    from fusion_cowork.deck_pipeline.adapters import studio_http

    monkeypatch.delenv("FUSION_AGENT_STUDIO_URL", raising=False)
    monkeypatch.delenv("FUSION_AGENT_STUDIO_API_KEY", raising=False)
    monkeypatch.delenv("FUSION_DECK_ROLE_TIMEOUT", raising=False)
    adapter = studio_http.StudioHttpAdapter()
    assert adapter._base_url == "http://127.0.0.1:11442"
    assert adapter._api_key == ""
    assert adapter._role_timeout == 600.0
    await adapter.aclose()

    monkeypatch.setenv("FUSION_AGENT_STUDIO_URL", "http://studio.env:11442/")
    monkeypatch.setenv("FUSION_AGENT_STUDIO_API_KEY", "k-env")
    monkeypatch.setenv("FUSION_DECK_ROLE_TIMEOUT", "900")
    adapter_env = studio_http.StudioHttpAdapter()
    assert adapter_env._base_url == "http://studio.env:11442"
    assert adapter_env._api_key == "k-env"
    assert adapter_env._role_timeout == 900.0
    await adapter_env.aclose()

    adapter_explicit = studio_http.StudioHttpAdapter(base_url="http://x.test", api_key="k-x", role_timeout=30)
    assert adapter_explicit._base_url == "http://x.test"
    assert adapter_explicit._api_key == "k-x"
    assert adapter_explicit._role_timeout == 30.0
    await adapter_explicit.aclose()


@pytest.mark.asyncio
async def test_deck_triage_honors_max_wall_sec_env(monkeypatch):
    # issue #923: cloud-LLM deployments need a wall budget above the 180s
    # default; FUSION_DECK_MAX_WALL_SEC overrides state.budget before the
    # orchestrator runs. Invalid values keep the default (visible warning).
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        for env_value, expected in ((None, 180.0), ("1200", 1200.0), ("not-a-number", 180.0)):
            if env_value is None:
                monkeypatch.delenv("FUSION_DECK_MAX_WALL_SEC", raising=False)
            else:
                monkeypatch.setenv("FUSION_DECK_MAX_WALL_SEC", env_value)
            node = NodeRegistry.create("deck_triage")
            assert node is not None
            with patch.object(
                OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"themes": []}
            ):
                result = await node.execute({"task_prompt": "deck for X", "trace_id": "t-wall"})
            assert result.status.value == "success"
            assert result.data["deck_state"]["budget"]["max_wall_sec"] == expected
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_deck_triage_honors_max_tokens_env(monkeypatch):
    # cn run_b38c09d29228 (2026-12-29): the token budget (120k default) was
    # exhausted during the first visual patch evaluation, so the second round
    # — where the deterministic L1 fallback trims take effect — never ran and
    # delivery rolled back. FUSION_DECK_MAX_TOKENS mirrors the wall override.
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        for env_value, expected in ((None, 120000), ("200000", 200000), ("not-a-number", 120000)):
            if env_value is None:
                monkeypatch.delenv("FUSION_DECK_MAX_TOKENS", raising=False)
            else:
                monkeypatch.setenv("FUSION_DECK_MAX_TOKENS", env_value)
            node = NodeRegistry.create("deck_triage")
            assert node is not None
            with patch.object(
                OfficeHttpAdapter, "get_deck_schema", new_callable=AsyncMock, return_value={"themes": []}
            ):
                result = await node.execute({"task_prompt": "deck for X", "trace_id": "t-tokens"})
            assert result.status.value == "success"
            assert result.data["deck_state"]["budget"]["max_tokens"] == expected
    finally:
        NodeRegistry.restore(snap)


@pytest.mark.asyncio
async def test_eval_visual_maps_assessment_fields_to_gate_shape():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    vlm_report = {
        "slide_assessments": [
            {
                "slide_id": "s1",
                "critical_defects": ["text_truncated"],
                "actionable_fixes": [],
                "readability": 4.0,
                "hierarchy": 4.0,
                "alignment": 4.0,
                "density_balance": 4.0,
            },
            {
                "slide_id": "s2",
                "critical_defects": [],
                "actionable_fixes": [],
                "readability": 4.5,
                "hierarchy": 4.0,
                "alignment": 4.5,
                "density_balance": 4.0,
            },
        ]
    }
    renders = [{"slide_id": "s1"}, {"slide_id": "s2"}]
    out = await adapter.eval_visual("j-vis", renders, vlm_report)
    assert out.passed is False
    assert "s1" in out.failed_slide_defects
    assert "s2" not in out.failed_slide_defects


@pytest.mark.asyncio
async def test_eval_visual_assessment_without_mapping_does_not_score_zero():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    vlm_report = {
        "slide_assessments": [
            {
                "slide_id": "s1",
                "critical_defects": [],
                "readability": 5.0,
                "hierarchy": 5.0,
                "alignment": 5.0,
                "density_balance": 5.0,
            }
        ]
    }
    out = await adapter.eval_visual("j-clean", [{"slide_id": "s1"}], vlm_report)
    assert out.passed is True


@pytest.mark.asyncio
async def test_harness_adapter_research_rejects_navigation_and_dictionary_sources():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    dossier = {
        "facets_required": 4,
        "facets_satisfied": 4,
        "citations": [
            {"ref_id": "R1", "url": "https://www.baidu.com/"},
            {"ref_id": "R2", "url": "https://www.hgcha.com/zidian/5d11e9dd.html"},
            {"ref_id": "R3", "url": "https://arxiv.org/abs/2401.00001"},
        ],
        "inline_refs": [],
        "quant_metrics": 4,
    }
    out = await adapter.eval_research("j1", dossier)
    assert out.passed is False
    assert out.citation_count == 1
    assert any("relevant" in gap or "evidence" in gap for gap in out.gap_queries)


@pytest.mark.asyncio
async def test_harness_adapter_rejects_percent_encoded_dictionary_and_encyclopedia_sources():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    adapter = HarnessLocalAdapter()
    dossier = {
        "facets_required": 4,
        "facets_satisfied": 4,
        "citations": [
            {"ref_id": "R1", "url": "https://baike.baidu.com/item/%E5%B8%AE/4012240"},
            {"ref_id": "R2", "url": "https://www.zdic.net/hans/%E5%B8%AE"},
            {"ref_id": "R3", "url": "https://www.hanyuguoxue.com/zidian/zi-24110"},
            {"ref_id": "R4", "url": "https://www.hgcha.com/zidian/5d11e9dd.html"},
            {"ref_id": "R5", "url": "https://www.baidu.com/"},
        ],
        "inline_refs": [],
        "quant_metrics": 4,
    }
    out = await adapter.eval_research("j-run21", dossier)
    assert out.passed is False
    assert out.citation_count == 0
