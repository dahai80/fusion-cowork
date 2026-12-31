from __future__ import annotations

import copy

import pytest

from fusion_cowork.deck_pipeline import (
    TERMINAL_STATES,
    BudgetConfig,
    DeckJobState,
    DeckOrchestrator,
    JobState,
    PatchRejectedError,
    RenderPoolUnavailableError,
    ResearchGateResult,
    RevisionMismatchError,
    StaticGateResult,
    VisualGateResult,
)


class FakeStore:
    def __init__(self):
        self.saved = []

    async def save(self, state):
        self.saved.append(copy.deepcopy(state))

    async def load(self, job_id):
        return next((s for s in reversed(self.saved) if s.job_id == job_id), None)


class FakeOffice:
    def __init__(self):
        self.calls = []
        self.revision = 0
        self.render_results = []
        self.patch_results = []
        self.compile_error = None
        self.compile_asts = []

    async def get_deck_schema(self, job_id, theme_id="tech_dark"):
        self.calls.append(("get_deck_schema", job_id))
        return {"theme": theme_id}

    async def compile_deck(self, job_id, ast, strict_mode=False):
        self.calls.append(("compile_deck", job_id))
        self.compile_asts.append(copy.deepcopy(ast))
        if self.compile_error:
            raise self.compile_error
        self.revision = 1
        return self._response(diagnostics=[])

    def _response(self, diagnostics=None, previews=None):
        return {
            "deck_id": "deck-1",
            "revision": self.revision,
            "new_revision": self.revision,
            "artifact": {"pptx_uri": f"pptx://rev-{self.revision}"},
            "slide_manifest": [{"slide_id": "s1", "content_hash": f"h{self.revision}"}],
            "diagnostics": diagnostics or [],
            "previews": previews or [],
        }

    async def render_preview(self, job_id, deck_id, revision, slide_ids, dpi=150):
        self.calls.append(("render_preview", job_id, dpi))
        if self.render_results:
            result = self.render_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return {"renders": [{"slide_id": "s1", "score": 4.5}]}

    async def patch_slide(
        self, job_id, deck_id, expected_revision, operations, rerender_affected=False, preview_dpi=150
    ):
        self.calls.append(("patch_slide", job_id, expected_revision, rerender_affected))
        if self.patch_results:
            result = self.patch_results.pop(0)
            if isinstance(result, Exception):
                raise result
            self.revision = result
        else:
            self.revision += 1
        return self._response(previews=[{"slide_id": "s1"}] if rerender_affected else [])

    async def get_manifest(self, job_id, deck_id):
        self.calls.append(("get_manifest", job_id))
        return self.revision, [{"slide_id": "s1", "content_hash": f"h{self.revision}"}]


class FakeStudio:
    def __init__(self):
        self.calls = []
        self.gate_visual = []
        self.patch_calls = []
        self.plan_ast = None

    async def run_researcher(self, job_id, prompt, gap_queries=None, tenant_id=""):
        self.calls.append(("run_researcher", job_id, gap_queries))
        return {
            "sections": [{"title": "Research", "content": "Evidence"}],
            "citations": [{"ref_id": gap_queries[0] if gap_queries else "r1", "title": "Paper"}],
        }, 10

    async def plan_ast_chunked(self, job_id, prompt, schema, dossier):
        self.calls.append(("plan_ast_chunked", job_id))
        if self.plan_ast is not None:
            return copy.deepcopy(self.plan_ast), 10
        return {"slides": [{"slide_id": "s1", "title": "Result"}]}, 10

    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [{"op": "replace_slide", "slide_id": "s1"}], 10

    async def run_visual_qa(self, job_id, renders, image_fetcher=None):
        self.calls.append(("run_visual_qa", job_id))
        return {"pages": [{"slide_id": "s1", "score": 4.5}]}, 10

    async def aclose(self):
        self.calls.append(("aclose",))


class FakeHarness:
    def __init__(self):
        self.calls = []
        self.research_results = []
        self.static_results = []
        self.visual_results = []

    async def eval_research(self, job_id, dossier, user_prompt="", corpus_texts=None, extra_latin_terms=None):
        self.calls.append(("eval_research", job_id))
        return (
            self.research_results.pop(0) if self.research_results else ResearchGateResult(passed=True, citation_count=3)
        )

    async def eval_static(self, job_id, compile_resp):
        self.calls.append(("eval_static", job_id))
        return self.static_results.pop(0) if self.static_results else StaticGateResult(passed=True, static_score=0.9)

    async def eval_visual(self, job_id, renders, vlm_report):
        self.calls.append(("eval_visual", job_id))
        return self.visual_results.pop(0) if self.visual_results else VisualGateResult(passed=True, visual_score=0.9)


def make_pipeline(route_mode="deep_research"):
    office, studio, harness, store = FakeOffice(), FakeStudio(), FakeHarness(), FakeStore()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-800", user_prompt="Build a research deck", route_mode=route_mode)
    return state, orchestrator, office, studio, harness, store


def test_state_contract_defaults_and_terminal_states():
    state = DeckJobState(job_id="j", user_prompt="p")
    assert len(JobState) == 13
    assert {JobState.DELIVERED, JobState.DELIVERED_DEGRADED, JobState.FAILED_SAFE} == TERMINAL_STATES
    assert state.budget == BudgetConfig()
    assert state.budget.max_wall_sec == 180
    assert state.budget.max_tokens == 120_000
    assert state.budget.max_total_patch_calls == 5
    assert state.slide_patch_history == {}
    with pytest.raises(ValueError):
        DeckJobState(job_id="j", user_prompt="p", route_mode="unknown")


async def test_happy_path_persists_every_step_and_propagates_job_id():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    assert result.pptx_uri == "pptx://rev-1"
    assert result.revision == 1
    assert result.harness_score == 0.9
    assert [s.state for s in store.saved] == [
        JobState.RESEARCHING,
        JobState.GATE_RESEARCH,
        JobState.PLANNING_AST,
        JobState.COMPILING,
        JobState.GATE_STATIC,
        JobState.RENDERING_PREVIEW,
        JobState.VISUAL_REVIEW,
        JobState.DELIVERED,
    ]
    assert await store.load("job-800") == store.saved[-1]
    for calls in (office.calls, studio.calls, harness.calls):
        assert calls and all(call[1] == "job-800" for call in calls)


async def test_direct_authoring_skips_research():
    state, orchestrator, office, studio, harness, store = make_pipeline("direct_authoring")
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    assert not any(call[0] == "run_researcher" for call in studio.calls)
    assert store.saved[0].state == JobState.PLANNING_AST


async def test_incremental_research_merges_citations():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.research_results = [
        ResearchGateResult(passed=False, citation_count=1, gap_queries=["gap"]),
        ResearchGateResult(passed=True, citation_count=2),
    ]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    assert [c["ref_id"] for c in state.research_dossier["citations"]] == ["r1", "gap"]
    assert len(state.research_dossier["sections"]) == 2
    researcher_calls = [call for call in studio.calls if call[0] == "run_researcher"]
    assert researcher_calls[0][2] is None
    assert researcher_calls[1][2] == ["gap"]


async def test_research_circuit_breaks_after_two_stagnant_rounds():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    state.budget.max_research_retries = 5
    harness.research_results = [
        ResearchGateResult(passed=False, citation_count=1, gap_queries=["r1"]),
        ResearchGateResult(passed=False, citation_count=1, gap_queries=["r1"]),
        ResearchGateResult(passed=False, citation_count=1, gap_queries=["r1"]),
    ]
    result = await orchestrator.run(state)
    assert result.status == JobState.FAILED_SAFE
    assert state.retries.research == 2
    assert state.research_stagnant_rounds == 2
    assert len([call for call in studio.calls if call[0] == "run_researcher"]) == 3
    assert "DEGRADED_PARTIAL_RESEARCH" in state.degradation_flags


async def test_research_gate_failure_cannot_author_a_deck_after_retries():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.research_results = [
        ResearchGateResult(passed=False, citation_count=0, gap_queries=["relevant technical evidence missing"]),
        ResearchGateResult(passed=False, citation_count=0, gap_queries=["relevant technical evidence missing"]),
        ResearchGateResult(passed=False, citation_count=0, gap_queries=["relevant technical evidence missing"]),
    ]
    result = await orchestrator.run(state)
    assert result.status == JobState.FAILED_SAFE
    assert result.degradation_flags == ["DEGRADED_PARTIAL_RESEARCH"]
    assert not any(call[0] == "plan_ast_chunked" for call in studio.calls)
    assert not any(call[0] == "compile_deck" for call in office.calls)


async def test_revision_conflict_realigns_and_replays():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.static_results = [
        StaticGateResult(passed=False, static_score=0.4, blocking_slide_ids=["s1"], error_count=1),
        StaticGateResult(passed=True, static_score=0.9),
    ]
    office.patch_results = [RevisionMismatchError(7, [{"slide_id": "s1"}]), 8]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    patch_calls = [call for call in office.calls if call[0] == "patch_slide"]
    assert [call[2] for call in patch_calls] == [1, 7]
    assert state.retries.revision_conflict == 1


async def test_patch_rejection_counts_against_budget_and_retries():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.static_results = [
        StaticGateResult(passed=False, static_score=0.4, blocking_slide_ids=["s1"], error_count=1),
        StaticGateResult(passed=True, static_score=0.9),
    ]
    office.patch_results = [PatchRejectedError("invalid patch op: layout mismatch"), 8]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    patch_calls = [call for call in office.calls if call[0] == "patch_slide"]
    assert len(patch_calls) == 2
    assert state.retries.static_patch == 2
    patcher_calls = [call for call in studio.calls if call[0] == "generate_slide_patches"]
    assert len(patcher_calls) == 2


async def test_patch_rejection_exhausts_budget_to_failed_safe_without_run_crash():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.static_results = [
        StaticGateResult(passed=False, static_score=0.4, blocking_slide_ids=["s1"], error_count=1),
    ] * 20
    office.patch_results = [PatchRejectedError("invalid patch op: duplicate slide_id")] * 20
    result = await orchestrator.run(state)
    assert result.status == JobState.FAILED_SAFE
    assert "L4_NO_VALID_ARTIFACT" in result.degradation_flags
    patch_calls = [call for call in office.calls if call[0] == "patch_slide"]
    assert len(patch_calls) <= state.budget.max_static_patch_rounds + 1


async def test_compile_pretrim_citations_over_deck_cap():
    # cn production run_b7f2e3fc24cb (2026-12-29): planner emitted a slide with
    # 10 citations against the office-api DeckAST cap of 8; compile 422'd the
    # whole deck and the run died L4_COMPILE_SERVICE_FAILURE with no repair
    # loop. The orchestrator must trim deterministically before compile,
    # keeping citations referenced by slide text first, then original order.
    state, orchestrator, office, studio, harness, store = make_pipeline()
    studio.plan_ast = {
        "slides": [
            {
                "slide_id": "s1",
                "layout": "kpi_grid",
                "title": "Findings [R9] and [R10]",
                "body": {"kind": "kpi_grid", "cards": [{"value": "3.2x", "label": "speed"}]},
                "citations": [
                    {"ref_id": f"R{i}", "label": f"Paper {i}", "url": f"https://arxiv.org/abs/2402.1165{i}"}
                    for i in range(1, 11)
                ],
            }
        ]
    }
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    assert office.compile_asts, "compile must have been called"
    sent = office.compile_asts[0]["slides"][0]["citations"]
    assert len(sent) == 8
    refs = [c["ref_id"] for c in sent]
    assert refs[:2] == ["R9", "R10"], "text-referenced citations must survive the trim first"
    assert all(ref in refs for ref in ("R1", "R6")), "remaining slots follow original order"
    assert "R7" not in refs and "R8" not in refs


async def test_compile_citations_at_cap_pass_through_untouched():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    studio.plan_ast = {
        "slides": [
            {
                "slide_id": "s1",
                "layout": "kpi_grid",
                "title": "Findings",
                "body": {"kind": "kpi_grid", "cards": [{"value": "3.2x", "label": "speed"}]},
                "citations": [
                    {"ref_id": f"R{i}", "label": f"Paper {i}", "url": f"https://arxiv.org/abs/2402.1165{i}"}
                    for i in range(1, 9)
                ],
            }
        ]
    }
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    sent = office.compile_asts[0]["slides"][0]["citations"]
    assert [c["ref_id"] for c in sent] == [f"R{i}" for i in range(1, 9)]


async def test_visual_patch_rejection_retries_within_budget_then_rolls_back():
    # cn production run_4679f524b577 (2026-12-29): a visual patch round was
    # rejected by office-api (422, body.kind/layout mismatch) and
    # PatchRejectedError crashed the visual patch node — #944 only guarded the
    # static patch path. The visual path must consume the round within its
    # budget and roll back to the best revision instead of dying FAILED_SAFE.
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.8, failed_slide_defects={"s1": ["overlap"]}),
    ] * 20
    office.patch_results = [PatchRejectedError("invalid patch op: 27 validation errors for DeckAST")] * 20
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L3_VISUAL_RETRY_EXHAUSTED_ROLLBACK" in result.degradation_flags
    assert result.revision == 1, "must roll back to the best revision instead of crashing"
    patch_calls = [call for call in office.calls if call[0] == "patch_slide"]
    assert len(patch_calls) <= state.budget.max_visual_patch_rounds + 1


def test_patch_operations_align_body_kind_to_layout():
    # cn production run_4679f524b577: patcher emitted a cover-layout slide with
    # body.kind="two_column_split"; office-api validates patch payloads with
    # the same discriminated union as compile. Layout is authoritative.
    state, orchestrator, office, studio, harness, store = make_pipeline()
    operations = [
        {
            "op": "replace_slide",
            "slide_id": "s1",
            "slide": {
                "slide_id": "s1",
                "layout": "cover",
                "title": "Cover",
                "body": {"kind": "two_column_split", "left": {}, "right": {}},
            },
        },
        {
            "op": "insert_after",
            "target_slide_id": "s1",
            "slide": {
                "slide_id": "s2",
                "layout": "chart_callout",
                "title": "Chart",
                "body": {"kind": "cover"},
            },
        },
        {"op": "delete_slide", "slide_id": "s3"},
    ]
    orchestrator._normalize_patch_operations(operations)
    assert operations[0]["slide"]["body"]["kind"] == "cover"
    assert operations[1]["slide"]["body"]["kind"] == "chart_callout"
    assert operations[2] == {"op": "delete_slide", "slide_id": "s3"}


async def test_l1_forces_split_instruction_on_repeated_slide():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.static_results = [
        StaticGateResult(passed=False, static_score=0.3, blocking_slide_ids=["s1"], error_count=1),
        StaticGateResult(passed=False, static_score=0.4, blocking_slide_ids=["s1"], error_count=1),
        StaticGateResult(passed=False, static_score=0.5, blocking_slide_ids=["s1"], error_count=1),
        StaticGateResult(passed=True, static_score=0.9),
    ]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    l1_calls = [call for call in studio.patch_calls if "s1" in call["l1_instructions"]]
    assert l1_calls, "a repeated failing slide must receive an L1 patch instruction"
    instruction = l1_calls[-1]["l1_instructions"]["s1"]
    assert "replace_slide + insert_after" in instruction
    assert "s1_p2" in instruction
    assert any(flag.startswith("L1_FORCE_SIMPLIFY:s1") for flag in state.degradation_flags)


async def test_marginal_gain_with_different_slide_rolls_back_to_high_water_revision():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.8, failed_slide_defects={"s1": ["overlap"]}),
        VisualGateResult(passed=False, visual_score=0.6, failed_slide_defects={"s2": ["overlap", "overflow"]}),
    ]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert result.revision == 1
    assert state.current_revision == 2
    assert "L3_MARGINAL_GAIN_STOP" in result.degradation_flags
    assert "L3_ROLLED_BACK_TO_HWM" in result.degradation_flags


async def test_render_retry_uses_96_dpi_then_succeeds():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    office.render_results = [RenderPoolUnavailableError("timeout"), {"renders": [{"slide_id": "s1"}]}]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED
    render_calls = [call for call in office.calls if call[0] == "render_preview"]
    assert [call[2] for call in render_calls] == [150, 96]
    assert not any(flag.startswith("L2_") for flag in result.degradation_flags)


async def test_render_outage_l2_bypasses_vlm():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    office.render_results = [RenderPoolUnavailableError("timeout"), RenderPoolUnavailableError("down")]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L2_RENDER_POOL_BYPASSED" in result.degradation_flags
    assert not any(call[0] == "run_visual_qa" for call in studio.calls)
    assert result.pptx_uri == "pptx://rev-1"


async def test_compile_failure_l4_preserves_research_fallback():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    office.compile_error = RuntimeError("compiler unavailable")
    result = await orchestrator.run(state)
    assert result.status == JobState.FAILED_SAFE
    assert "L4_COMPILE_SERVICE_FAILURE" in result.degradation_flags
    assert "Evidence" in result.fallback_markdown
    assert "[r1] Paper" in result.fallback_markdown
    assert result.pptx_uri is None


async def test_global_token_budget_stops_without_valid_artifact():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    state.used_tokens = state.budget.max_tokens
    result = await orchestrator.run(state)
    assert result.status == JobState.FAILED_SAFE
    assert "L3_GLOBAL_BUDGET_EXHAUSTED" in result.degradation_flags
    assert store.saved[-1].state == JobState.FAILED_SAFE


def test_cowork_runtime_state_survives_json_round_trip():
    from fusion_cowork.deck_pipeline.state import BestRevision

    state = DeckJobState(
        job_id="job-round-trip",
        user_prompt="Build a deck",
        trace_id="trace-823",
        gates_human=True,
        started_monotonic=17.5,
        best_revision=BestRevision(
            revision=3,
            pptx_uri="pptx://rev-3",
            harness_score=0.91,
            ast={"slides": [{"slide_id": "s1", "title": "Retained"}]},
        ),
    )

    restored = DeckJobState.model_validate(state.model_dump(mode="json"))

    assert restored.trace_id == "trace-823"
    assert restored.gates_human is True
    assert restored.started_monotonic == 17.5
    assert isinstance(restored.best_revision, BestRevision)
    assert restored.best_revision.ast == {"slides": [{"slide_id": "s1", "title": "Retained"}]}


def test_deck_pipeline_models_come_from_fusion_contracts():
    # Pin the issue #800 migration: shared deck models use canonical contracts.
    # Cowork subclasses only where its persisted runtime extends the schema.
    import fusion_contracts as fc

    from fusion_cowork.deck_pipeline import ports as dp_ports
    from fusion_cowork.deck_pipeline import state as dp_state

    assert issubclass(dp_state.BestRevision, fc.BestRevision)
    assert issubclass(dp_state.DeckJobState, fc.DeckJobState)
    assert set(dp_state.BestRevision.model_fields) - set(fc.BestRevision.model_fields) == {"ast", "visual_score"}
    assert set(dp_state.DeckJobState.model_fields) - set(fc.DeckJobState.model_fields) == {
        "trace_id",
        "gates_human",
        "started_monotonic",
        "active_wall_sec",  # issue #872: active time excludes inter-node HITL waits
        "ast_version",  # issue #831: AST schema migration hook
        "tenant_id",  # issue #907: authenticated caller identity
        "owner_id",  # issue #907: authenticated caller identity
        "site_job_id",  # issue #907: site dispatch job correlation
        "source_corpus",  # issue #935: fetched source excerpts for fact verification
        "verification",  # issue #935: deterministic claim verification report
    }
    assert dp_state.BudgetConfig is fc.BudgetConfig
    assert dp_state.DeliveryResult is fc.DeliveryResult
    assert dp_state.JobState is fc.JobState
    assert dp_state.RetryCounters is fc.RetryCounters
    assert dp_state.SlidePatchHistory is fc.SlidePatchHistory
    assert dp_ports.ResearchGateResult is fc.ResearchGateResult
    assert dp_ports.StaticGateResult is fc.StaticGateResult
    assert dp_ports.VisualGateResult is fc.VisualGateResult

    # Local-only symbols stay defined in this repo.
    assert issubclass(dp_state.RevisionMismatchError, Exception)
    assert issubclass(dp_state.RenderPoolUnavailableError, Exception)
    assert (
        frozenset({fc.JobState.DELIVERED, fc.JobState.DELIVERED_DEGRADED, fc.JobState.FAILED_SAFE})
        == dp_state.TERMINAL_STATES
    )


async def test_regressed_visual_patch_forces_l1_before_exhausting_rounds():
    state, orchestrator, office, studio, harness, store = make_pipeline()
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.8, failed_slide_defects={"s1": ["overlap"]}),
        VisualGateResult(passed=False, visual_score=0.6, failed_slide_defects={"s1": ["overlap", "overflow"]}),
        VisualGateResult(passed=False, visual_score=0.6, failed_slide_defects={"s1": ["overlap"]}),
    ]
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert state.retries.visual_patch == 2
    assert len(studio.patch_calls) == 2
    assert "FORCE_L1_SIMPLIFY" in studio.patch_calls[-1]["l1_instructions"]["s1"]
    assert "L3_MARGINAL_GAIN_STOP" not in result.degradation_flags
    assert "L3_ROLLED_BACK_TO_HWM" in result.degradation_flags
    assert result.revision == 1


DENSE_CARD_GRID_SLIDE = {
    "slide_id": "s1",
    "layout": "card_grid",
    "title": "Dense risk register",
    "body": {
        "kind": "card_grid",
        "grid": "2x2",
        "cards": [
            {
                "tag": "风险一",
                "heading": "隐性安全失效的长对话锁定",
                "points": [
                    "长对话早期锁定不安全立场而final-turn指标保持正常",
                    "评估体系存在结构性盲区无法覆盖该失效模式",
                    "必须以显式声明的方式登记该风险",
                ],
            },
            {
                "tag": "风险二",
                "heading": "batch语境退化",
                "points": [
                    "孤立被拒的harmful问题嵌入benign批次后引出有害回答",
                    "成因是alignment与refusal信号在批次内被稀释",
                    "不可归约为已知的in-context learning漏洞",
                ],
            },
            {
                "tag": "风险三",
                "heading": "指标错位",
                "points": [
                    "token吞吐与端到端延迟可能给出相反的排序结论",
                    "token级优化目标与文档级相关性目标错位",
                    "报告必须同时呈现两类指标",
                ],
            },
            {
                "tag": "风险四",
                "heading": "证据缺口",
                "points": [
                    "已检索文献均属检索方法学未覆盖引擎实测性能",
                    "强行构成性能结论属于证据错配须暂缓发布",
                    "下一轮以引擎专名与基准名组合查询补齐",
                ],
            },
        ],
    },
}


class SameDensePatchStudio(FakeStudio):
    # simulates the local run_90902ca6a044 patcher behavior: it receives the
    # FORCE_L1_SIMPLIFY instruction but returns a light edit that keeps the
    # same dense 2x2 card_grid instead of splitting the slide.
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": copy.deepcopy(DENSE_CARD_GRID_SLIDE),
            }
        ], 10


class CompliantSplitPatchStudio(FakeStudio):
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        split = copy.deepcopy(DENSE_CARD_GRID_SLIDE)
        split["body"] = {
            "kind": "card_grid",
            "grid": "2x2",
            "cards": DENSE_CARD_GRID_SLIDE["body"]["cards"][:2],
        }
        followup = {
            "slide_id": "s1_p2",
            "layout": "card_grid",
            "title": "Dense risk register (cont.)",
            "body": {
                "kind": "card_grid",
                "grid": "2x2",
                "cards": DENSE_CARD_GRID_SLIDE["body"]["cards"][2:],
            },
        }
        return [
            {"op": "replace_slide", "slide_id": "s1", "slide": split},
            {"op": "insert_after", "target_slide_id": "s1", "slide": followup},
        ], 10


def _dense_visual_pipeline(studio_cls):
    office, harness, store = FakeOffice(), FakeHarness(), FakeStore()
    studio = studio_cls()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-l1-trim", user_prompt="Build a research deck", route_mode="deep_research")
    state.current_ast = {"slides": [copy.deepcopy(DENSE_CARD_GRID_SLIDE)]}
    office.compile_asts.append(copy.deepcopy(state.current_ast))
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.5, failed_slide_defects={"s1": ["text_truncated"]}),
    ] * 20
    return state, orchestrator, office, studio, harness, store


async def test_l1_fallback_trims_dense_card_grid_when_patcher_ignores_split():
    # local run_90902ca6a044 (2026-12-29): the patcher ignored FORCE_L1_SIMPLIFY
    # and returned a same-layout light edit; the visual budget burned out on a
    # slide whose 4-card 2x2 grid cannot fit its text at the render font floor.
    # L1 compliance must be verified in code: no split and no layout downgrade
    # means the orchestrator applies a deterministic trim to the replace op.
    state, orchestrator, office, studio, harness, store = _dense_visual_pipeline(SameDensePatchStudio)
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L1_FALLBACK_TRIM:s1" in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    for card in slide["body"]["cards"]:
        assert len(card["points"]) <= 2
        for point in card["points"]:
            assert len(point) <= 24


async def test_l1_compliant_split_skips_deterministic_trim():
    state, orchestrator, office, studio, harness, store = _dense_visual_pipeline(CompliantSplitPatchStudio)
    result = await orchestrator.run(state)
    assert "L1_FALLBACK_TRIM:s1" not in result.degradation_flags
    slide_ids = [s["slide_id"] for s in state.current_ast["slides"]]
    assert "s1_p2" in slide_ids
    split_slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert len(split_slide["body"]["cards"]) == 2


DENSE_TWO_COLUMN_SLIDE = {
    "slide_id": "s1",
    "layout": "two_column_split",
    "title": "Method vs redline",
    "body": {
        "kind": "two_column_split",
        "variant": "contrast",
        "left": {
            "heading": "三条数据红线",
            "tone": "negative",
            "items": [
                {"label": "撤稿引用", "detail": "R1-R8 已全部排除出本轮调研的证据池"},
                {"label": "百科凑数", "detail": "仅采信一手文档与原始论文"},
                {"label": "主题错配", "detail": "跨域来源已在检索阶段过滤"},
                {"label": "数据造假", "detail": "无实测数据不产出图表结论"},
                {"label": "冗余引用", "detail": "重复来源合并后再进入清单"},
            ],
        },
        "right": {
            "heading": "调研五字诀",
            "tone": "positive",
            "items": [
                {"label": "深", "detail": "探求真相与深层规律不满足于表面结论"},
                {"label": "实", "detail": "以一手文档为准不接受转述信息"},
                {"label": "细", "detail": "分步编制调研方案逐项落实"},
                {"label": "准", "detail": "数字可溯源至原始出处"},
                {"label": "效", "detail": "以可核验的产出为目标"},
            ],
        },
    },
}


class SameDenseTwoColumnPatchStudio(FakeStudio):
    # simulates run_7a910d9ca8c3 (2026-12-29, cn prod): the patcher ignores the
    # FORCE_L1_SIMPLIFY instruction on a two_column_split slide whose 4+5 items
    # overflow the render font floor; the #947 fallback only trimmed card_grid,
    # so the defect persisted and delivery refused the artifact (L4_NO_VALID_ARTIFACT).
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": copy.deepcopy(DENSE_TWO_COLUMN_SLIDE),
            }
        ], 10


def _dense_two_column_visual_pipeline(studio_cls):
    office, harness, store = FakeOffice(), FakeHarness(), FakeStore()
    studio = studio_cls()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-l1-trim-col2", user_prompt="Build a research deck", route_mode="deep_research")
    state.current_ast = {"slides": [copy.deepcopy(DENSE_TWO_COLUMN_SLIDE)]}
    office.compile_asts.append(copy.deepcopy(state.current_ast))
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.5, failed_slide_defects={"s1": ["text_truncated"]}),
    ] * 20
    return state, orchestrator, office, studio, harness, store


DENSE_MATRIX_SLIDE = {
    "slide_id": "s1",
    "layout": "comparison_matrix",
    "title": "Retraction review",
    "body": {
        "kind": "comparison_matrix",
        "columns": [
            {"key": "id", "header": "arXiv 编号", "highlight": False},
            {"key": "reason", "header": "撤稿/移除原因", "highlight": False},
            {"key": "relevance", "header": "与推理引擎相关", "highlight": False},
        ],
        "rows": [
            {"id": "1005.0280 [R1]", "reason": "与 1008.2691 重复，行政撤稿", "relevance": "无"},
            {"id": "1304.1836 [R2]", "reason": "包含虚构内容并以化名提交", "relevance": "无"},
            {"id": "1011.5746 [R3] / 1001.2258 [R4]", "reason": "抄袭内容被撤稿", "relevance": "无"},
            {"id": "gr-qc/0703020 [R5]", "reason": "作者 G. Felici 为明显化名", "relevance": "无"},
            {"id": "1407.7158 [R7]", "reason": "提交者虚假隶属关系声明", "relevance": "无"},
        ],
        "footnote": "另有 1412.2200 因人身攻击被撤 [R8]；唯一未见撤稿标注的论文主题为开放量子系统控制，与推理引擎无关。",
    },
}

DENSE_FLOW_SLIDE = {
    "slide_id": "s1",
    "layout": "architecture_flow",
    "title": "Verification pipeline",
    "body": {
        "kind": "architecture_flow",
        "direction": "LR",
        "layers": [
            {
                "layer_id": "L1",
                "label": "来源池",
                "nodes": [
                    {"id": "n1", "label": "8 篇 arXiv 论文", "tone": "primary"},
                    {"id": "n2", "label": "1 条百科词条", "tone": "warn"},
                ],
            },
            {
                "layer_id": "L2",
                "label": "逐条核验",
                "nodes": [
                    {"id": "n3", "label": "撤稿记录核查", "tone": "neutral"},
                    {"id": "n4", "label": "作者身份核查", "tone": "neutral"},
                    {"id": "n5", "label": "主题相关性核查", "tone": "neutral"},
                ],
            },
            {
                "layer_id": "L3",
                "label": "结论判定",
                "nodes": [
                    {"id": "n6", "label": "全部不可用", "tone": "warn"},
                    {"id": "n7", "label": "如实披露缺口", "tone": "primary"},
                ],
            },
            {
                "layer_id": "L4",
                "label": "合规输出",
                "nodes": [{"id": "n8", "label": "绑定编号并请求补充", "tone": "primary"}],
            },
        ],
        "edges": [
            {"from": "n1", "to": "n3", "style": "solid"},
            {"from": "n2", "to": "n5", "style": "dashed"},
            {"from": "n5", "to": "n6", "style": "solid"},
            {"from": "n6", "to": "n8", "style": "solid"},
        ],
    },
}


class SameDenseMatrixPatchStudio(FakeStudio):
    # simulates run_79bca58066c9 (2026-12-29, cn prod): the patcher ignores the
    # FORCE_L1_SIMPLIFY instruction on a comparison_matrix slide whose 5 rows
    # render with unreadable contrast; the fallback has no matrix handler.
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": copy.deepcopy(DENSE_MATRIX_SLIDE),
            }
        ], 10


class SameDenseFlowPatchStudio(FakeStudio):
    # simulates run_79bca58066c9 (2026-12-29, cn prod): the patcher ignores the
    # FORCE_L1_SIMPLIFY instruction on an architecture_flow slide whose 4 layers
    # render with occluded nodes; the fallback has no flow handler.
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": copy.deepcopy(DENSE_FLOW_SLIDE),
            }
        ], 10


def _dense_single_slide_visual_pipeline(studio_cls, slide, office_cls=FakeOffice):
    office, harness, store = office_cls(), FakeHarness(), FakeStore()
    studio = studio_cls()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-l1-trim-mf", user_prompt="Build a research deck", route_mode="deep_research")
    state.current_ast = {"slides": [copy.deepcopy(slide)]}
    office.compile_asts.append(copy.deepcopy(state.current_ast))
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.5, failed_slide_defects={"s1": ["element_occluded"]}),
    ] * 20
    return state, orchestrator, office, studio, harness, store


async def test_l1_fallback_trims_dense_comparison_matrix_when_patcher_ignores():
    state, orchestrator, office, studio, harness, store = _dense_single_slide_visual_pipeline(
        SameDenseMatrixPatchStudio, DENSE_MATRIX_SLIDE
    )
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L1_FALLBACK_TRIM:s1" in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert len(slide["body"]["rows"]) <= 3
    for row in slide["body"]["rows"]:
        for cell in row.values():
            assert len(cell) <= 24
    assert len(slide["body"]["footnote"]) <= 60


async def test_l1_fallback_trims_dense_architecture_flow_when_patcher_ignores():
    state, orchestrator, office, studio, harness, store = _dense_single_slide_visual_pipeline(
        SameDenseFlowPatchStudio, DENSE_FLOW_SLIDE
    )
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L1_FALLBACK_TRIM:s1" in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert len(slide["body"]["layers"]) <= 3
    declared = set()
    for layer in slide["body"]["layers"]:
        assert len(layer["nodes"]) <= 2
        for node in layer["nodes"]:
            assert len(node["label"]) <= 16
            declared.add(node["id"])
    for edge in slide["body"]["edges"]:
        assert edge["from"] in declared
        assert edge["to"] in declared


async def test_l1_fallback_trims_dense_two_column_split_when_patcher_ignores_split():
    state, orchestrator, office, studio, harness, store = _dense_two_column_visual_pipeline(
        SameDenseTwoColumnPatchStudio
    )
    result = await orchestrator.run(state)
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L1_FALLBACK_TRIM:s1" in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    for column_key in ("left", "right"):
        items = slide["body"][column_key]["items"]
        assert len(items) <= 2
        for item in items:
            assert len(item["detail"]) <= 24


class InvalidDowngradePatchStudio(FakeStudio):
    # simulates run_ab4f876a560a (2026-12-30, cn prod): the patcher "downgraded"
    # the architecture_flow slide to two_column_split but returned a body missing
    # the required left/right panes; office-api rejected the whole patch round
    # with 21 DeckAST validation errors (smart union reported CoverBody kind
    # literal_error), forcing L3_VISUAL_RETRY_EXHAUSTED_ROLLBACK. The fallback
    # must verify the payload structure in code and rebuild from the current AST.
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        if not kwargs.get("l1_instructions"):
            # uninstructed round: a valid light edit, like prod round 1
            return [
                {
                    "op": "replace_slide",
                    "slide_id": "s1",
                    "slide": copy.deepcopy(DENSE_FLOW_SLIDE),
                }
            ], 10
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": {
                    "slide_id": "s1",
                    "layout": "two_column_split",
                    "title": "Verification pipeline",
                    "body": {"kind": "two_column_split", "variant": "contrast", "left": {"heading": "ok"}, "right": {}},
                },
            }
        ], 10


class ValidDowngradePatchStudio(FakeStudio):
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": {
                    "slide_id": "s1",
                    "layout": "two_column_split",
                    "title": "Verification pipeline",
                    "body": {
                        "kind": "two_column_split",
                        "variant": "contrast",
                        "left": {"heading": "Checks", "items": [{"label": "a", "detail": "b"}]},
                        "right": {"heading": "Verdict", "items": [{"label": "c", "detail": "d"}]},
                    },
                },
            }
        ], 10


class RecordingOffice(FakeOffice):
    def __init__(self):
        super().__init__()
        self.patch_operations = []

    async def patch_slide(self, job_id, deck_id, expected_revision, operations, **kwargs):
        self.patch_operations.append(copy.deepcopy(operations))
        return await super().patch_slide(job_id, deck_id, expected_revision, operations, **kwargs)


class CrashingPatchStudio(FakeStudio):
    # cn run_642d55bb856b (2026-12-30): the studio patch role crashed on
    # malformed LLM output (17 validation errors) and the exception propagated,
    # failing the whole deck run (FAILED_SAFE) even though the deterministic
    # trim could have resolved the instructed slides. A patch-role failure with
    # pending L1 instructions must fall back to the trim path instead.
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        if kwargs.get("l1_instructions"):
            raise RuntimeError("studio role run failed role=patch: 17 validation errors for Model")
        return [], 10


async def test_patch_role_crash_with_l1_instructions_falls_back_to_trim():
    state, orchestrator, office, studio, harness, store = _dense_single_slide_visual_pipeline(
        CrashingPatchStudio, DENSE_MATRIX_SLIDE
    )
    # the deterministic trim rebuilds from the current AST, so the planned AST
    # must carry the dense matrix body the trim operates on.
    studio.plan_ast = {"slides": [copy.deepcopy(DENSE_MATRIX_SLIDE)]}
    result = await orchestrator.run(state)
    assert "L3_PATCH_ROLE_FAILED_TRIM_FALLBACK" in result.degradation_flags
    assert "L1_FALLBACK_TRIM:s1" in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert len(slide["body"]["rows"]) <= 3


class RogueSlidePatchStudio(FakeStudio):
    # cn run_92218895de9c (2026-12-30): with no L1 instructions pending the
    # patcher returned an op with NO layout and a kpi_grid body over what the
    # union resolved as a cover body (31 validation errors); _normalize's
    # layout-authoritative kind rewrite cannot fire without a layout, so the
    # op reached office-api, the round 422'd and delivery was refused
    # (L4_NO_VALID_ARTIFACT). Payload validation must cover every round, not
    # only instructed slides.
    async def generate_slide_patches(self, job_id, **kwargs):
        self.calls.append(("generate_slide_patches", job_id))
        self.patch_calls.append(copy.deepcopy(kwargs))
        return [
            {
                "op": "replace_slide",
                "slide_id": "s1",
                "slide": {
                    "slide_id": "s1",
                    "title": "Broken",
                    "body": {"kind": "kpi_grid", "cards": []},
                },
            }
        ], 10


async def test_invalid_patch_payload_dropped_even_without_l1_instructions():
    state, orchestrator, office, studio, harness, store = _dense_single_slide_visual_pipeline(
        RogueSlidePatchStudio, DENSE_MATRIX_SLIDE
    )
    studio.plan_ast = {"slides": [copy.deepcopy(DENSE_MATRIX_SLIDE)]}
    result = await orchestrator.run(state)
    assert "L4_NO_VALID_ARTIFACT" not in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert slide["body"]["kind"] == "comparison_matrix"


async def test_l1_fallback_rebuilds_when_patcher_downgrade_body_invalid():
    state, orchestrator, office, studio, harness, store = _dense_single_slide_visual_pipeline(
        InvalidDowngradePatchStudio, DENSE_FLOW_SLIDE, office_cls=RecordingOffice
    )
    result = await orchestrator.run(state)
    assert "L1_FALLBACK_TRIM:s1" in result.degradation_flags
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert slide["layout"] == "architecture_flow"
    assert len(slide["body"]["layers"]) <= 3
    sent = office.patch_operations[-1][0]
    assert sent["slide"]["body"]["kind"] == "architecture_flow"


async def test_l1_patcher_valid_downgrade_passes_through_untrimmed():
    state, orchestrator, office, studio, harness, store = _dense_single_slide_visual_pipeline(
        ValidDowngradePatchStudio, DENSE_FLOW_SLIDE
    )
    # visual gate fails once (round 1), then passes so the downgraded slide is
    # accepted without a second FORCE_L1_SIMPLIFY round on the new layout.
    harness.visual_results = [
        VisualGateResult(passed=False, visual_score=0.5, failed_slide_defects={"s1": ["element_occluded"]}),
        VisualGateResult(passed=True, visual_score=0.9, failed_slide_defects={}),
    ] * 10
    await orchestrator.run(state)
    slide = next(s for s in state.current_ast["slides"] if s["slide_id"] == "s1")
    assert slide["layout"] == "two_column_split"
    assert slide["body"]["left"]["heading"] == "Checks"
