# issue #800: single-step deck state machine with L1-L4 degradation and HWM rollback.
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from . import uma
from .ports import AgentStudioPort, HarnessGatePort, OfficeMCPPort, StateStorePort, extra_latin_terms_from_topic
from .state import (
    TERMINAL_STATES,
    BestRevision,
    DeckJobState,
    DeliveryResult,
    JobState,
    PatchRejectedError,
    RenderPoolUnavailableError,
    RevisionMismatchError,
    SlidePatchHistory,
)

logger = logging.getLogger(__name__)
StateHandler = Callable[[DeckJobState], Awaitable[JobState]]

# L1 fallback trim caps (see _enforce_l1_fallback): deliberately tighter than
# office-api's lint budget (card_grid max 42 chars/point) because the render
# font floor overflows a 4-card 2x2 grid long before the lint limit trips.
L1_FALLBACK_MAX_POINTS_PER_CARD = 2
L1_FALLBACK_MAX_POINT_CHARS = 24
L1_FALLBACK_MAX_HEADING_CHARS = 16
L1_FALLBACK_MAX_MATRIX_ROWS = 3
L1_FALLBACK_MAX_CELL_CHARS = 24
L1_FALLBACK_MAX_FOOTNOTE_CHARS = 60
L1_FALLBACK_MAX_FLOW_LAYERS = 3
L1_FALLBACK_MAX_NODES_PER_LAYER = 2
L1_FALLBACK_MAX_NODE_LABEL_CHARS = 16


class DeckOrchestrator:
    def __init__(
        self,
        office: OfficeMCPPort,
        studio: AgentStudioPort,
        harness: HarnessGatePort,
        store: StateStorePort,
    ) -> None:
        self._office = office
        self._studio = studio
        self._harness = harness
        self._store = store
        self._handlers: dict[JobState, StateHandler] = {
            JobState.INIT_TRIAGE: self._on_init_triage,
            JobState.RESEARCHING: self._on_researching,
            JobState.GATE_RESEARCH: self._on_gate_research,
            JobState.PLANNING_AST: self._on_planning_ast,
            JobState.COMPILING: self._on_compiling,
            JobState.GATE_STATIC: self._on_gate_static,
            JobState.PATCHING_STATIC: self._on_patching_static,
            JobState.RENDERING_PREVIEW: self._on_rendering_preview,
            JobState.VISUAL_REVIEW: self._on_visual_review,
            JobState.PATCHING_VISUAL: self._on_patching_visual,
        }

    async def run(self, state: DeckJobState) -> DeliveryResult:
        state.started_monotonic = time.monotonic()
        from .ast_migration import migrate_state

        migrate_state(state)
        try:
            while state.state not in TERMINAL_STATES:
                if self._is_global_budget_exhausted(state, self._elapsed(state)):
                    self._flag(state, "L3_GLOBAL_BUDGET_EXHAUSTED")
                    state.state = self._resolve_budget_cutoff_state(state)
                    await self._save(state)
                    break
                handler = self._handlers[state.state]
                logger.info(f"deck pipeline step: job={state.job_id} state={state.state.value}")
                next_state = await handler(state)
                state.state = next_state
                await self._save(state)
            return self._build_delivery(state)
        finally:
            state.active_wall_sec = self._elapsed(state)

    async def run_phase(self, state: DeckJobState, phase_states) -> DeckJobState:
        # issue #872: each workflow-node invocation is a separate active window.
        # Re-base the clock so time spent waiting for a human gate or queued
        # between DAG nodes is not charged to the processing wall budget.
        state.started_monotonic = time.monotonic()
        from .ast_migration import migrate_state

        migrate_state(state)
        active = set(phase_states)
        try:
            while state.state in active:
                if self._is_global_budget_exhausted(state, self._elapsed(state)):
                    self._flag(state, "L3_GLOBAL_BUDGET_EXHAUSTED")
                    state.state = self._resolve_budget_cutoff_state(state)
                    await self._save(state)
                    break
                logger.info(f"deck pipeline phase step: job={state.job_id} state={state.state.value}")
                state.state = await self._handlers[state.state](state)
                await self._save(state)
            return state
        finally:
            # Persist the folded active total on every exit, including handler
            # failure, so resume cannot resurrect an under-counted budget.
            state.active_wall_sec = self._elapsed(state)
            logger.info(
                f"deck active wall: job={state.job_id} active_wall_sec={state.active_wall_sec:.3f}"
                f" budget_sec={state.budget.max_wall_sec}"
            )
            await self._save(state)

    async def _save(self, state: DeckJobState) -> None:
        await self._store.save(state.model_copy(deep=True))

    @staticmethod
    def _flag(state: DeckJobState, flag: str) -> None:
        if flag not in state.degradation_flags:
            state.degradation_flags.append(flag)
            logger.warning(f"deck pipeline degradation: job={state.job_id} flag={flag}")

    async def _on_init_triage(self, state: DeckJobState) -> JobState:
        state.deck_schema = await self._office.get_deck_schema(state.job_id)
        return JobState.PLANNING_AST if state.route_mode == "direct_authoring" else JobState.RESEARCHING

    async def _on_researching(self, state: DeckJobState) -> JobState:
        dossier, tokens = await self._studio.run_researcher(
            state.job_id,
            state.user_prompt,
            gap_queries=state.research_gap_queries or None,
            tenant_id=state.tenant_id,
        )
        state.used_tokens += tokens
        state.research_dossier = self._merge_dossier(state.research_dossier, dossier)
        # issue #935: ground the fact verifier with real page excerpts for the
        # citations the researcher just produced (bounded, failure-tolerant).
        try:
            from .verify import fetch_source_excerpts

            excerpts = await fetch_source_excerpts(state.research_dossier)
            if excerpts:
                seen = {entry.get("url") for entry in state.source_corpus}
                state.source_corpus.extend(e for e in excerpts if e.get("url") not in seen)
        except Exception as exc:
            logger.warning(f"deck source excerpt fetch skipped: job={state.job_id} error={exc}")
        return JobState.GATE_RESEARCH

    async def _on_gate_research(self, state: DeckJobState) -> JobState:
        assert state.research_dossier is not None
        gate = await self._harness.eval_research(
            state.job_id,
            state.research_dossier,
            user_prompt=state.user_prompt,
            # issue #961 follow-up: corpus entries carry url+text (page excerpts),
            # not always a title field — feed title plus a text head so the
            # relevance haystack sees the actual source content.
            corpus_texts=[
                (str(e.get("title") or "") + " " + str(e.get("text") or "")[:600]).strip()
                for e in state.source_corpus
                if isinstance(e, dict)
            ],
            # issue #973: a Chinese prompt cannot match an English corpus via
            # CJK bigrams; the researcher's derived topic_en supplies the
            # Latin topical terms so real English evidence can pass.
            extra_latin_terms=extra_latin_terms_from_topic(str(state.research_dossier.get("topic_en") or "")),
        )
        if gate.passed:
            return JobState.PLANNING_AST
        no_new_citations = state.retries.research > 0 and gate.citation_count <= state.last_citation_count
        state.research_stagnant_rounds = state.research_stagnant_rounds + 1 if no_new_citations else 0
        state.last_citation_count = gate.citation_count
        if state.retries.research >= state.budget.max_research_retries or state.research_stagnant_rounds >= 2:
            self._flag(state, "DEGRADED_PARTIAL_RESEARCH")
            return JobState.FAILED_SAFE
        state.retries.research += 1
        state.research_gap_queries = gate.gap_queries
        return JobState.RESEARCHING

    async def _on_planning_ast(self, state: DeckJobState) -> JobState:
        assert state.deck_schema is not None
        try:
            ast, tokens = await self._studio.plan_ast_chunked(
                state.job_id, state.user_prompt, state.deck_schema, state.research_dossier
            )
        except Exception as exc:
            logger.error(f"deck AST planning failed: job={state.job_id} error={exc}")
            self._flag(state, "L4_EDITOR_INVALID_AST")
            return JobState.FAILED_SAFE
        state.used_tokens += tokens
        if not isinstance(ast, dict) or not isinstance(ast.get("slides"), list):
            self._flag(state, "L4_EDITOR_INVALID_AST")
            return JobState.FAILED_SAFE
        state.current_ast = ast
        state.dirty_slide_ids = [str(s["slide_id"]) for s in ast["slides"]]
        # issue #935: deterministic external fact verification — every numeric
        # claim in the AST is checked against the retrieved source corpus.
        # High unverifiable ratio on a grounded corpus is flagged honestly;
        # an empty corpus (offline retrieval) skips flagging to avoid noise.
        try:
            from .verify import verify_ast

            report = verify_ast(ast, state.research_dossier, state.source_corpus)
            state.verification = report
            if report["corpus_chars"] > 0 and report["total_claims"] >= 4 and report["unverified_ratio"] > 0.5:
                self._flag(state, "L3_UNVERIFIED_CLAIMS_HIGH")
        except Exception as exc:
            logger.warning(f"deck fact verification skipped: job={state.job_id} error={exc}")
        return JobState.COMPILING

    @staticmethod
    def _normalize_slide_bodies(ast: dict[str, Any]) -> None:
        # Integration acceptance 2026-12-26 (fusion-office#158 follow-up): the
        # editor role emits slide bodies whose discriminated `kind` does not
        # always match the slide `layout` (e.g. kind="section_divider" on a
        # cover slide), which the office-api compile union rejects deck-wide
        # with a 422. The layout is authoritative — the compiler derives all
        # geometry from it — so realign body.kind and drop bodies for layouts
        # that carry no body schema.
        for slide in ast.get("slides") or []:
            if not isinstance(slide, dict):
                continue
            body = slide.get("body")
            layout = str(slide.get("layout") or "")
            if isinstance(body, dict) and layout:
                if str(body.get("kind") or "") != layout:
                    body["kind"] = layout

    @staticmethod
    def _trim_slide_citations(ast: dict[str, Any], job_id: str, cap: int = 8) -> None:
        # cn production run_b7f2e3fc24cb (2026-12-29): the planner emitted a
        # slide with 10 citations against the office-api DeckAST cap of 8;
        # compile 422'd deck-wide and the run died L4_COMPILE_SERVICE_FAILURE
        # with no repair loop. Deterministic trim before compile: citations
        # referenced by slide text survive first, then original order.
        for slide in ast.get("slides") or []:
            if not isinstance(slide, dict):
                continue
            citations = slide.get("citations")
            if not isinstance(citations, list) or len(citations) <= cap:
                continue
            text = json.dumps({k: v for k, v in slide.items() if k != "citations"}, ensure_ascii=False)
            cited = set(re.findall(r"\[R\d+\]", text))
            entries = list(citations)

            def rank(index: int, entries: list[Any] = entries, cited: set[str] = cited) -> tuple[int, int]:
                entry = entries[index]
                ref_id = str(entry.get("ref_id") or "") if isinstance(entry, dict) else ""
                return (0 if f"[{ref_id}]" in cited else 1, index)

            kept = sorted(range(len(entries)), key=rank)[:cap]
            trimmed = [entries[i] for i in kept]
            logger.warning(
                f"deck citations trimmed: job={job_id} slide={slide.get('slide_id')} "
                f"kept={len(trimmed)} dropped={len(citations) - len(trimmed)}"
            )
            slide["citations"] = trimmed

    async def _on_compiling(self, state: DeckJobState) -> JobState:
        assert state.current_ast is not None
        self._normalize_slide_bodies(state.current_ast)
        self._trim_slide_citations(state.current_ast, job_id=state.job_id)
        try:
            resp = await self._office.compile_deck(state.job_id, state.current_ast, strict_mode=False)
        except Exception as exc:
            logger.error(f"deck compilation failed: job={state.job_id} error={exc}")
            self._flag(state, "L4_COMPILE_SERVICE_FAILURE")
            return JobState.FAILED_SAFE
        state.deck_id = str(resp["deck_id"])
        state.current_revision = int(resp["revision"])
        state.current_pptx_uri = resp.get("artifact", {}).get("pptx_uri")
        state.slide_manifest = list(resp.get("slide_manifest", []))
        state.last_diagnostics = list(resp.get("diagnostics", []))
        return JobState.GATE_STATIC

    async def _on_gate_static(self, state: DeckJobState) -> JobState:
        gate = await self._harness.eval_static(
            state.job_id, {"diagnostics": state.last_diagnostics, "slide_manifest": state.slide_manifest}
        )
        state.last_static_score = gate.static_score
        if gate.passed:
            self._maybe_update_best_revision(
                state,
                score=0.5 * gate.static_score,
                warning_count=gate.warning_count,
                visual_score=gate.static_score,
            )
            return JobState.VISUAL_REVIEW if state.pending_previews else JobState.RENDERING_PREVIEW
        if (
            state.retries.static_patch >= state.budget.max_static_patch_rounds
            or state.retries.total_patch_calls >= state.budget.max_total_patch_calls
        ):
            if state.best_revision is not None:
                self._flag(state, "L3_STATIC_RETRY_EXHAUSTED_ROLLBACK")
                return JobState.DELIVERED_DEGRADED
            self._flag(state, "L4_NO_VALID_ARTIFACT")
            return JobState.FAILED_SAFE
        state.dirty_slide_ids = gate.blocking_slide_ids
        self._evaluate_l1_downgrade(state, {sid: ["static_error"] for sid in gate.blocking_slide_ids})
        return JobState.PATCHING_STATIC

    async def _on_patching_static(self, state: DeckJobState) -> JobState:
        state.retries.static_patch += 1
        state.pending_previews.clear()
        try:
            return await self._execute_patch_round(state, rerender_affected=False)
        except PatchRejectedError as exc:
            # issue #986: office-api rejected the patch payload (422). Consume
            # this round and let the patcher regenerate within the static
            # patch budget instead of crashing the run node.
            logger.warning(f"deck patch rejected: job={state.job_id} round={state.retries.static_patch} error={exc}")
            if (
                state.retries.static_patch >= state.budget.max_static_patch_rounds
                or state.retries.total_patch_calls >= state.budget.max_total_patch_calls
            ):
                if state.best_revision is not None:
                    self._flag(state, "L3_STATIC_RETRY_EXHAUSTED_ROLLBACK")
                    return JobState.DELIVERED_DEGRADED
                self._flag(state, "L4_NO_VALID_ARTIFACT")
                return JobState.FAILED_SAFE
            return JobState.PATCHING_STATIC

    async def _on_rendering_preview(self, state: DeckJobState) -> JobState:
        assert state.deck_id is not None
        target_slides = state.dirty_slide_ids or [str(s["slide_id"]) for s in state.slide_manifest]
        for attempt, dpi in enumerate((150, 96)):
            try:
                resp = await self._office.render_preview(
                    state.job_id, state.deck_id, state.current_revision, target_slides, dpi=dpi
                )
                state.pending_previews = list(resp.get("renders", []))
                return JobState.VISUAL_REVIEW
            except RenderPoolUnavailableError as exc:
                state.retries.infra_transient += 1
                logger.warning(f"deck preview unavailable: job={state.job_id} dpi={dpi} error={exc}")
                if attempt == 0:
                    await asyncio.sleep(1)
                    continue
                self._flag(state, "L2_RENDER_POOL_BYPASSED")
                return JobState.DELIVERED_DEGRADED
        return JobState.DELIVERED_DEGRADED

    async def _on_visual_review(self, state: DeckJobState) -> JobState:
        # issue #830: UMA stagger — wait for soffice workers to exit and the
        # free-memory floor to hold before the VLM loads; on pressure, bypass
        # via the existing L2 degradation instead of OOM-thrashing the host.
        lease: uma.MemoryLease | None = None
        if uma.enabled():
            lease = uma.MemoryLease(job_id=state.job_id)
            try:
                await lease.__aenter__()
            except uma.MemoryPressureError as exc:
                logger.warning(f"deck VLM window unavailable (uma stagger): job={state.job_id} error={exc}")
                self._flag(state, "L2_VLM_UNAVAILABLE_BYPASSED")
                return JobState.DELIVERED_DEGRADED
        try:
            try:
                vlm_report, tokens = await self._studio.run_visual_qa(
                    state.job_id,
                    state.pending_previews,
                    image_fetcher=getattr(self._office, "fetch_render_bytes", None),
                )
                state.used_tokens += tokens
            except Exception as exc:
                logger.warning(f"deck VLM unavailable: job={state.job_id} error={exc}")
                self._flag(state, "L2_VLM_UNAVAILABLE_BYPASSED")
                return JobState.DELIVERED_DEGRADED
        finally:
            if lease is not None:
                await lease.__aexit__(None, None, None)
        gate = await self._harness.eval_visual(state.job_id, state.pending_previews, vlm_report)
        composite = round(0.5 * state.last_static_score + 0.5 * gate.visual_score, 4)
        self._maybe_update_best_revision(
            state,
            score=composite,
            warning_count=len(state.last_diagnostics),
            visual_score=gate.visual_score,
        )
        if gate.passed:
            state.pending_previews.clear()
            return JobState.DELIVERED
        gain = composite - state.last_composite_score
        stagnating = (
            state.retries.visual_patch > 0
            and gain < state.budget.min_score_gain_per_round
            and not set(gate.failed_slide_defects).intersection(state.visual_defects)
        )
        state.last_composite_score = composite
        if (
            stagnating
            or state.retries.visual_patch >= state.budget.max_visual_patch_rounds
            or state.retries.total_patch_calls >= state.budget.max_total_patch_calls
        ):
            self._flag(state, "L3_MARGINAL_GAIN_STOP" if stagnating else "L3_VISUAL_RETRY_EXHAUSTED")
            return JobState.DELIVERED_DEGRADED
        state.visual_defects = dict(gate.failed_slide_defects)
        state.dirty_slide_ids = list(gate.failed_slide_defects)
        if self._evaluate_l1_downgrade(state, gate.failed_slide_defects):
            self._flag(state, "L3_ALL_DIRTY_SLIDES_OSCILLATING")
            return JobState.DELIVERED_DEGRADED
        return JobState.PATCHING_VISUAL

    async def _on_patching_visual(self, state: DeckJobState) -> JobState:
        state.retries.visual_patch += 1
        try:
            return await self._execute_patch_round(state, rerender_affected=True)
        except PatchRejectedError as exc:
            # issue #986 sibling (cn run_4679f524b577): office-api rejected a
            # visual patch round (422). #944 only guarded the static path —
            # consume the round within the visual patch budget and roll back
            # to the best revision instead of crashing the run node.
            logger.warning(
                f"deck visual patch rejected: job={state.job_id} round={state.retries.visual_patch} error={exc}"
            )
            if (
                state.retries.visual_patch >= state.budget.max_visual_patch_rounds
                or state.retries.total_patch_calls >= state.budget.max_total_patch_calls
            ):
                if state.best_revision is not None:
                    self._flag(state, "L3_VISUAL_RETRY_EXHAUSTED_ROLLBACK")
                    return JobState.DELIVERED_DEGRADED
                self._flag(state, "L4_NO_VALID_ARTIFACT")
                return JobState.FAILED_SAFE
            return JobState.PATCHING_VISUAL

    @staticmethod
    def _normalize_patch_operations(operations: list[dict[str, Any]] | None) -> None:
        # cn production run_4679f524b577 (2026-12-29): the patcher emitted a
        # cover-layout slide with body.kind="two_column_split"; office-api
        # validates patch payloads against the same discriminated union as
        # compile and 422'd the whole op batch. The layout is authoritative —
        # same rule as _normalize_slide_bodies, applied to replace/insert ops.
        for op in operations or []:
            if not isinstance(op, dict):
                continue
            kind = str(op.get("op") or "")
            if kind not in ("replace_slide", "insert_after"):
                continue
            slide = op.get("slide")
            if not isinstance(slide, dict):
                continue
            body = slide.get("body")
            layout = str(slide.get("layout") or "")
            if isinstance(body, dict) and layout and str(body.get("kind") or "") != layout:
                body["kind"] = layout

    @staticmethod
    def _body_structurally_valid(body: dict[str, Any]) -> bool:
        # Mirrors the required fields of office_api.deck_ast body models. The
        # body union is a plain pydantic smart union (not discriminated), so a
        # patcher-produced body missing its kind's required fields surfaces as
        # cross-candidate errors (e.g. CoverBody.kind literal_error) and a 422
        # on the whole patch op.
        kind = str(body.get("kind") or "")
        if kind == "cover":
            return True
        if kind == "section_divider":
            return bool(body.get("section_index")) and bool(body.get("framing_question"))
        if kind == "kpi_grid":
            cards = body.get("cards")
            return isinstance(cards, list) and 1 <= len(cards) <= 4
        if kind == "comparison_matrix":
            columns = body.get("columns")
            rows = body.get("rows")
            return isinstance(columns, list) and len(columns) >= 2 and isinstance(rows, list) and len(rows) >= 1
        if kind == "timeline":
            milestones = body.get("milestones")
            return isinstance(milestones, list) and 2 <= len(milestones) <= 5
        if kind == "two_column_split":
            panes = (body.get("left"), body.get("right"))
            return all(
                isinstance(pane, dict) and isinstance(pane.get("heading"), str) and bool(pane.get("heading"))
                for pane in panes
            )
        if kind == "card_grid":
            cards = body.get("cards")
            return (
                body.get("grid") in ("2x2", "1x3", "2x3")
                and isinstance(cards, list)
                and len(cards) >= 1
                and all(
                    isinstance(card, dict)
                    and isinstance(card.get("heading"), str)
                    and bool(card.get("heading"))
                    and isinstance(card.get("points"), list)
                    and bool(card.get("points"))
                    for card in cards
                )
            )
        if kind == "architecture_flow":
            layers = body.get("layers")
            return (
                isinstance(layers, list)
                and len(layers) >= 1
                and all(
                    isinstance(layer, dict)
                    and isinstance(layer.get("layer_id"), str)
                    and bool(layer.get("layer_id"))
                    and isinstance(layer.get("nodes"), list)
                    and bool(layer.get("nodes"))
                    for layer in layers
                )
            )
        if kind == "chart_callout":
            insights = body.get("insights")
            return isinstance(body.get("chart"), dict) and isinstance(insights, list) and 1 <= len(insights) <= 3
        return False

    @classmethod
    def _slide_structurally_valid(cls, slide: Any) -> bool:
        if not isinstance(slide, dict):
            return False
        body = slide.get("body")
        if not isinstance(body, dict):
            return False
        if not isinstance(slide.get("title"), str) or not slide.get("title"):
            return False
        if str(slide.get("layout") or "") != str(body.get("kind") or ""):
            return False
        return cls._body_structurally_valid(body)

    def _drop_invalid_patch_payloads(self, state: DeckJobState, operations: list[dict[str, Any]]) -> None:
        # cn run_92218895de9c (2026-12-30): with no L1 instructions pending the
        # patcher returned an op whose body failed the office-api DeckAST union
        # (kpi_grid fields over a cover body, 31 validation errors); the whole
        # patch round 422'd and the run refused delivery (L4_NO_VALID_ARTIFACT).
        # Payload validation must therefore cover every round, not only
        # instructed slides — an invalid replace/insert payload is dropped here
        # so the deterministic fallbacks below stay in control.
        kept: list[dict[str, Any]] = []
        for op in operations:
            if (
                isinstance(op, dict)
                and op.get("op") in ("replace_slide", "insert_after")
                and not self._slide_structurally_valid(op.get("slide"))
            ):
                logger.warning(
                    f"deck patch dropping invalid op payload: job={state.job_id} op={op.get('op')} "
                    f"slide={(op.get('slide') or {}).get('slide_id') if isinstance(op.get('slide'), dict) else None}"
                )
                continue
            kept.append(op)
        operations[:] = kept

    def _enforce_l1_fallback(
        self, state: DeckJobState, operations: list[dict[str, Any]], instructed_ids: list[str]
    ) -> None:
        # Local run_90902ca6a044 (2026-12-29): the patcher received the
        # FORCE_L1_SIMPLIFY instruction but returned a light edit that kept the
        # same dense 2x2 card_grid, so the visual budget burned out on a slide
        # whose text cannot fit the render font floor (text_truncated). L1
        # compliance is verified in code: a split slide ({id}_p2) or a layout
        # downgrade counts as executed; anything else gets a deterministic
        # trim applied to the replace op before it is sent to office-api.
        if not instructed_ids:
            return
        current_by_id = {str(s.get("slide_id")): s for s in state.current_ast.get("slides", [])}
        for slide_id in instructed_ids:
            current_layout = str((current_by_id.get(slide_id) or {}).get("layout") or "")
            insert_op = next(
                (
                    op
                    for op in operations
                    if isinstance(op, dict)
                    and op.get("op") == "insert_after"
                    and str((op.get("slide") or {}).get("slide_id") or "").startswith(f"{slide_id}_p2")
                ),
                None,
            )
            replace_op = next(
                (
                    op
                    for op in operations
                    if isinstance(op, dict) and op.get("op") == "replace_slide" and op.get("slide_id") == slide_id
                ),
                None,
            )
            # cn run_ab4f876a560a (2026-12-30): the patcher "downgraded" a flow
            # slide to two_column_split but returned a body without the required
            # left/right panes; office-api rejected the whole patch round with
            # DeckAST validation errors and the pipeline rolled back to the
            # high-water mark. Payloads claiming L1 compliance must validate
            # against the body schema in code; invalid ops are dropped and the
            # deterministic trim runs on the current AST instead.
            if insert_op is not None and not self._slide_structurally_valid(insert_op.get("slide")):
                logger.warning(
                    f"deck L1 fallback dropping invalid split op: job={state.job_id} slide={slide_id} "
                    f"payload_slide_id={(insert_op.get('slide') or {}).get('slide_id')}"
                )
                operations.remove(insert_op)
                insert_op = None
            if replace_op is not None and not self._slide_structurally_valid(replace_op.get("slide")):
                logger.warning(
                    f"deck L1 fallback dropping invalid replace op: job={state.job_id} slide={slide_id} "
                    f"layout={(replace_op.get('slide') or {}).get('layout')}"
                )
                operations.remove(replace_op)
                replace_op = None
            split = insert_op is not None
            downgraded = replace_op is not None and str((replace_op.get("slide") or {}).get("layout") or "") not in (
                "",
                current_layout,
            )
            if split or downgraded:
                continue
            if replace_op is None:
                source = current_by_id.get(slide_id)
                if source is None:
                    continue
                replace_op = {"op": "replace_slide", "slide_id": slide_id, "slide": copy.deepcopy(source)}
                operations.append(replace_op)
            slide = replace_op.get("slide")
            if not isinstance(slide, dict):
                continue
            body = slide.get("body")
            if not isinstance(body, dict):
                logger.warning(
                    f"deck L1 fallback unsupported layout: job={state.job_id} slide={slide_id} "
                    f"layout={slide.get('layout')}"
                )
                continue
            body_kind = str(body.get("kind") or "")
            if body_kind == "card_grid":
                self._trim_card_grid(body)
            elif body_kind == "two_column_split":
                # run_7a910d9ca8c3 (2026-12-29, cn prod): a two_column_split
                # slide with 4+5 items per column also overflows the render
                # font floor; skipping it left an unresolved error-severity
                # defect and delivery refused the artifact (L4_NO_VALID_ARTIFACT).
                self._trim_two_column_split(body)
            elif body_kind == "comparison_matrix":
                # run_79bca58066c9 (2026-12-29, cn prod): a 5-row comparison
                # matrix rendered with unreadable contrast (VLM gate); the
                # fallback had no matrix handler, so the defect persisted and
                # the patch budget burned out on an untrimmable slide.
                self._trim_comparison_matrix(body)
            elif body_kind == "architecture_flow":
                # run_79bca58066c9 (2026-12-29, cn prod): a 4-layer flow with
                # up to 3 nodes per layer rendered with occluded nodes (VLM
                # gate); same missing-handler burnout as the matrix case.
                self._trim_architecture_flow(body)
            else:
                logger.warning(
                    f"deck L1 fallback unsupported layout: job={state.job_id} slide={slide_id} "
                    f"layout={slide.get('layout')}"
                )
                continue
            self._flag(state, f"L1_FALLBACK_TRIM:{slide_id}")
            logger.warning(f"deck L1 fallback trim applied: job={state.job_id} slide={slide_id}")

    @staticmethod
    def _trim_card_grid(body: dict[str, Any]) -> None:
        for card in body.get("cards") or []:
            if not isinstance(card, dict):
                continue
            heading = card.get("heading")
            if isinstance(heading, str) and len(heading) > L1_FALLBACK_MAX_HEADING_CHARS:
                card["heading"] = heading[:L1_FALLBACK_MAX_HEADING_CHARS]
            points = card.get("points")
            if isinstance(points, list):
                card["points"] = [
                    point[:L1_FALLBACK_MAX_POINT_CHARS] if isinstance(point, str) else point
                    for point in points[:L1_FALLBACK_MAX_POINTS_PER_CARD]
                ]

    @staticmethod
    def _trim_comparison_matrix(body: dict[str, Any]) -> None:
        rows = body.get("rows")
        if isinstance(rows, list):
            body["rows"] = rows[:L1_FALLBACK_MAX_MATRIX_ROWS]
            for row in body["rows"]:
                if isinstance(row, dict):
                    for key, cell in row.items():
                        if isinstance(cell, str):
                            row[key] = cell[:L1_FALLBACK_MAX_CELL_CHARS]
        footnote = body.get("footnote")
        if isinstance(footnote, str):
            body["footnote"] = footnote[:L1_FALLBACK_MAX_FOOTNOTE_CHARS]

    @staticmethod
    def _trim_architecture_flow(body: dict[str, Any]) -> None:
        layers = body.get("layers")
        if not isinstance(layers, list):
            return
        body["layers"] = layers[:L1_FALLBACK_MAX_FLOW_LAYERS]
        declared: set[str] = set()
        for layer in body["layers"]:
            if not isinstance(layer, dict):
                continue
            nodes = layer.get("nodes")
            if isinstance(nodes, list):
                layer["nodes"] = nodes[:L1_FALLBACK_MAX_NODES_PER_LAYER]
                for node in layer["nodes"]:
                    if isinstance(node, dict):
                        if isinstance(node.get("label"), str):
                            node["label"] = node["label"][:L1_FALLBACK_MAX_NODE_LABEL_CHARS]
                        declared.add(str(node.get("id")))
        edges = body.get("edges")
        if isinstance(edges, list):
            body["edges"] = [
                edge
                for edge in edges
                if isinstance(edge, dict) and str(edge.get("from")) in declared and str(edge.get("to")) in declared
            ]

    @staticmethod
    def _trim_two_column_split(body: dict[str, Any]) -> None:
        # Same caps as _trim_card_grid: at most L1_FALLBACK_MAX_POINTS_PER_CARD
        # items per column, each detail truncated to L1_FALLBACK_MAX_POINT_CHARS.
        for column in ("left", "right"):
            col = body.get(column)
            if not isinstance(col, dict):
                continue
            items = col.get("items")
            if isinstance(items, list):
                trimmed = []
                for item in items[:L1_FALLBACK_MAX_POINTS_PER_CARD]:
                    if isinstance(item, dict) and isinstance(item.get("detail"), str):
                        item = {**item, "detail": item["detail"][:L1_FALLBACK_MAX_POINT_CHARS]}
                    trimmed.append(item)
                col["items"] = trimmed

    async def _execute_patch_round(self, state: DeckJobState, *, rerender_affected: bool) -> JobState:
        assert state.deck_id is not None and state.deck_schema is not None and state.current_ast is not None
        try:
            ops, tokens = await self._studio.generate_slide_patches(
                job_id=state.job_id,
                schema=state.deck_schema,
                current_ast=state.current_ast,
                dirty_slide_ids=state.dirty_slide_ids,
                diagnostics=state.last_diagnostics,
                visual_defects=state.visual_defects,
                l1_instructions=state.pending_l1_instructions,
            )
            state.used_tokens += tokens
            instructed_ids = list(state.pending_l1_instructions)
            state.pending_l1_instructions.clear()
        except Exception as exc:
            # cn run_642d55bb856b (2026-12-30): the studio patch role crashed on
            # malformed LLM output and the exception failed the whole run even
            # though the deterministic trim could have resolved the instructed
            # slides. With pending L1 instructions, skip the patcher and trim
            # the current AST directly; without them there is no deterministic
            # fallback, so re-raise.
            if not state.pending_l1_instructions:
                raise
            logger.warning(
                f"deck patch role failed, falling back to deterministic trim: job={state.job_id} error={exc}"
            )
            self._flag(state, "L3_PATCH_ROLE_FAILED_TRIM_FALLBACK")
            ops, tokens = [], 0
            instructed_ids = list(state.pending_l1_instructions)
            state.pending_l1_instructions.clear()
        self._normalize_patch_operations(ops)
        self._drop_invalid_patch_payloads(state, ops)
        self._enforce_l1_fallback(state, ops, instructed_ids)
        try:
            resp = await self._patch_with_optimistic_lock(state, ops, rerender_affected=rerender_affected)
        except RenderPoolUnavailableError as exc:
            logger.warning(f"deck patch render unavailable: job={state.job_id} error={exc}")
            self._flag(state, "L2_PATCH_RERENDER_SKIPPED")
            return JobState.DELIVERED_DEGRADED
        if resp is None:
            self._flag(state, "L3_REVISION_CONFLICT_ABORT")
            return JobState.DELIVERED_DEGRADED if state.best_revision is not None else JobState.FAILED_SAFE
        state.retries.total_patch_calls += 1
        state.current_ast = self.apply_ast_operations(state.current_ast, ops)
        state.current_revision = int(resp["new_revision"])
        state.current_pptx_uri = resp.get("artifact", {}).get("pptx_uri")
        state.last_diagnostics = list(resp.get("diagnostics", []))
        state.pending_previews = list(resp.get("previews", [])) if rerender_affected else []
        _, state.slide_manifest = await self._office.get_manifest(state.job_id, state.deck_id)
        self._record_slide_hashes(state, state.dirty_slide_ids)
        return JobState.GATE_STATIC

    async def _patch_with_optimistic_lock(
        self, state: DeckJobState, operations: list[dict[str, Any]], *, rerender_affected: bool
    ) -> dict[str, Any] | None:
        assert state.deck_id is not None
        for attempt in range(3):
            try:
                return await self._office.patch_slide(
                    job_id=state.job_id,
                    deck_id=state.deck_id,
                    expected_revision=state.current_revision,
                    operations=operations,
                    rerender_affected=rerender_affected,
                    preview_dpi=150,
                )
            except RevisionMismatchError as exc:
                state.retries.revision_conflict += 1
                state.current_revision = exc.latest_revision
                state.slide_manifest = exc.slide_manifest
                logger.warning(
                    f"deck patch revision conflict: job={state.job_id} attempt={attempt + 1} latest={exc.latest_revision}"
                )
                if attempt == 2:
                    return None
            except RenderPoolUnavailableError:
                if rerender_affected:
                    self._flag(state, "L2_PATCH_RERENDER_SKIPPED")
                    return await self._office.patch_slide(
                        job_id=state.job_id,
                        deck_id=state.deck_id,
                        expected_revision=state.current_revision,
                        operations=operations,
                        rerender_affected=False,
                        preview_dpi=96,
                    )
                raise
        return None

    def _evaluate_l1_downgrade(self, state: DeckJobState, defect_map: dict[str, list[str]]) -> bool:
        hash_index = {str(s["slide_id"]): str(s.get("content_hash") or "") for s in state.slide_manifest}
        mutable: list[str] = []
        for slide_id, defects in defect_map.items():
            history = state.slide_patch_history.setdefault(slide_id, SlidePatchHistory())
            current_hash = hash_index.get(slide_id, "")
            oscillating = (current_hash and current_hash in history.seen_hashes) or (
                history.patch_count > 0 and len(defects) >= history.last_defect_count
            )
            history.last_defect_count = len(defects)
            if history.patch_count >= state.budget.max_slide_patches:
                continue
            if oscillating or history.patch_count >= 2:
                if history.l1_downgraded:
                    continue
                history.l1_downgraded = True
                self._flag(state, f"L1_FORCE_SIMPLIFY:{slide_id}")
                state.pending_l1_instructions[slide_id] = (
                    "FORCE_L1_SIMPLIFY: Split dense tables/cards into two slides with replace_slide + insert_after "
                    f"using {slide_id}_p2, or downgrade architecture_flow to two_column_split/card_grid."
                )
            mutable.append(slide_id)
        state.dirty_slide_ids = mutable
        return not mutable

    @staticmethod
    def apply_ast_operations(ast: dict[str, Any], operations: list[dict[str, Any]]) -> dict[str, Any]:
        updated = copy.deepcopy(ast)
        slides = list(updated.get("slides", []))
        for operation in operations:
            kind = operation.get("op")
            if kind == "replace_slide":
                if "slide" not in operation:
                    continue
                index = next(i for i, slide in enumerate(slides) if slide.get("slide_id") == operation["slide_id"])
                slides[index] = copy.deepcopy(operation["slide"])
            elif kind == "delete_slide":
                slides = [slide for slide in slides if slide.get("slide_id") != operation["slide_id"]]
            elif kind == "insert_after":
                index = next(
                    i for i, slide in enumerate(slides) if slide.get("slide_id") == operation["target_slide_id"]
                )
                slides.insert(index + 1, copy.deepcopy(operation["slide"]))
            elif kind == "reorder_slides":
                by_id = {slide.get("slide_id"): slide for slide in slides}
                slides = [by_id[slide_id] for slide_id in operation["slide_ids"]]
            else:
                raise ValueError(f"unsupported deck AST patch op: {kind}")
        updated["slides"] = slides
        return updated

    @staticmethod
    def _record_slide_hashes(state: DeckJobState, touched_ids: list[str]) -> None:
        hash_index = {str(s["slide_id"]): str(s.get("content_hash") or "") for s in state.slide_manifest}
        for slide_id in touched_ids:
            history = state.slide_patch_history.setdefault(slide_id, SlidePatchHistory())
            history.patch_count += 1
            if content_hash := hash_index.get(slide_id):
                history.seen_hashes.append(content_hash)

    @staticmethod
    def _maybe_update_best_revision(
        state: DeckJobState,
        *,
        score: float,
        warning_count: int,
        visual_score: float | None = None,
    ) -> None:
        if not state.current_pptx_uri:
            return
        current = state.best_revision
        visual_regressed = bool(
            current
            and current.visual_score is not None
            and visual_score is not None
            and visual_score < current.visual_score
        )
        promote = not visual_regressed and (
            current is None
            or score > current.harness_score
            or (score == current.harness_score and warning_count < current.remaining_warnings)
        )
        if promote:
            state.best_revision = BestRevision(
                revision=state.current_revision,
                pptx_uri=state.current_pptx_uri,
                harness_score=round(score, 4),
                remaining_warnings=warning_count,
                diagnostics_snapshot=list(state.last_diagnostics),
                ast=copy.deepcopy(state.current_ast),
                visual_score=visual_score,
            )

    @staticmethod
    def _elapsed(state: DeckJobState) -> float:
        # active_wall_sec holds completed phases; the monotonic delta covers
        # only this invocation, so persisted timestamps never bill HITL waits.
        return state.active_wall_sec + max(0.0, time.monotonic() - state.started_monotonic)

    @staticmethod
    def _is_global_budget_exhausted(state: DeckJobState, elapsed_sec: float) -> bool:
        return elapsed_sec >= state.budget.max_wall_sec or state.used_tokens >= state.budget.max_tokens

    @staticmethod
    def _resolve_budget_cutoff_state(state: DeckJobState) -> JobState:
        return JobState.DELIVERED_DEGRADED if state.best_revision is not None else JobState.FAILED_SAFE

    def _build_delivery(self, state: DeckJobState) -> DeliveryResult:
        if state.state in (JobState.DELIVERED, JobState.DELIVERED_DEGRADED) and state.best_revision:
            if state.best_revision.revision != state.current_revision:
                self._flag(state, "L3_ROLLED_BACK_TO_HWM")
            return DeliveryResult(
                job_id=state.job_id,
                status=state.state,
                pptx_uri=state.best_revision.pptx_uri,
                revision=state.best_revision.revision,
                harness_score=state.best_revision.harness_score,
                degradation_flags=state.degradation_flags,
                residual_warnings=state.best_revision.diagnostics_snapshot,
            )
        return DeliveryResult(
            job_id=state.job_id,
            status=JobState.FAILED_SAFE,
            degradation_flags=state.degradation_flags,
            fallback_markdown=self._render_l4_fallback_markdown(state),
        )

    @staticmethod
    def _normalize_citations(citations: list[Any]) -> list[dict[str, Any]]:
        normalized: dict[str, dict[str, Any]] = {}
        for index, citation in enumerate(citations, start=1):
            if isinstance(citation, str):
                url = citation.strip()
                if not url:
                    continue
                item = {"ref_id": f"url-{url}", "url": url, "title": url}
            elif isinstance(citation, dict):
                item = dict(citation)
                item.setdefault("ref_id", str(item.get("url") or f"citation-{index}"))
            else:
                logger.warning(f"deck citation ignored: unsupported type={type(citation).__name__}")
                continue
            normalized[str(item["ref_id"])] = item
        return list(normalized.values())

    @classmethod
    def _merge_dossier(cls, old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
        merged = dict(new)
        if old:
            merged = dict(old)
            merged.update({key: value for key, value in new.items() if key not in ("sections", "citations")})
            merged["sections"] = list(old.get("sections", [])) + list(new.get("sections", []))
        citations = list((old or {}).get("citations", [])) + list(new.get("citations", []))
        merged["citations"] = cls._normalize_citations(citations)
        return merged

    @staticmethod
    def _render_l4_fallback_markdown(state: DeckJobState) -> str:
        dossier = state.research_dossier or {}
        lines = [f"# {state.user_prompt} (safe fallback dossier)", ""]
        if state.degradation_flags:
            lines.extend(["## Degradation flags", ""])
            lines.extend(f"- {flag}" for flag in state.degradation_flags)
            lines.append("")
        for section in dossier.get("sections", []):
            lines.extend([f"## {section.get('title', 'Untitled section')}", str(section.get("content", "")), ""])
        for citation in DeckOrchestrator._normalize_citations(list(dossier.get("citations", []))):
            lines.append(f"- [{citation.get('ref_id')}] {citation.get('title', citation.get('url', ''))}")
        lines.extend(["", "## Slide outline"])
        for index, slide in enumerate((state.current_ast or {}).get("slides", []), start=1):
            lines.append(f"{index}. {slide.get('title', slide.get('slide_id', 'Untitled slide'))}")
        return "\n".join(lines)
