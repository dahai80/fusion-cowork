# issue #823: HarnessGatePort adapter over the fusion-harness Python package.
# Harness gates are deterministic (no LLM); this adapter only translates
# result shapes between the two contracts. Translation is pure code.

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from fusion_harness.gates import research_gate, static_gate, visual_gate

from fusion_cowork.deck_pipeline.ports import (
    HarnessGatePort,
    ResearchGateResult,
    StaticGateResult,
    VisualGateResult,
)

logger = logging.getLogger(__name__)

_SEARCH_HOSTS = {"baidu.com", "www.baidu.com", "bing.com", "www.bing.com", "google.com", "www.google.com"}
_DICTIONARY_TOKENS = ("zidian", "dictionary", "dict/", "word/", "hanzi", "definition")


def _is_technical_evidence(citation: Any) -> bool:
    url = str(citation.get("url") or "") if isinstance(citation, dict) else str(citation)
    parsed = urlparse(url)
    host = parsed.hostname or ""
    path = parsed.path.lower()
    if not host or host in _SEARCH_HOSTS:
        return False
    if any(token in path for token in _DICTIONARY_TOKENS):
        return False
    if host in {"baike.baidu.com", "www.zdic.net", "zdic.net", "www.hgcha.com", "hgcha.com"}:
        return False
    return bool(url.startswith(("http://", "https://", "doi:10.")))


class HarnessLocalAdapter(HarnessGatePort):
    def __init__(self) -> None:
        logger.info("HarnessLocalAdapter init (in-process fusion-harness)")

    async def eval_research(self, job_id: str, dossier: dict[str, Any]) -> ResearchGateResult:
        citations = dossier.get("citations") or []
        inline_refs = dossier.get("inline_refs") or []
        citation_urls = [
            str(c.get("url") or "") if isinstance(c, dict) else str(c) for c in citations if _is_technical_evidence(c)
        ]
        rejected = len(citations) - len(citation_urls)
        if rejected:
            logger.warning(
                "harness.eval_research job=%s rejected %d navigation/dictionary citations",
                job_id,
                rejected,
            )
        facets_required = int(dossier.get("facets_required") or 0)
        facets_satisfied = int(dossier.get("facets_satisfied") or 0)
        if facets_required < 1:
            # The studio ResearchDossier schema does not emit facet counters, but
            # the harness gate requires facets_required >= 1. Derive both from the
            # distinct facets actually covered by dossier sections; this is the
            # only facet signal available on this side of the contract.
            covered = sorted(
                {
                    str((s or {}).get("facet") or "").strip()
                    for s in (dossier.get("sections") or [])
                    if isinstance(s, dict) and str((s or {}).get("facet") or "").strip()
                }
            )
            facets_required = len(covered)
            facets_satisfied = len(covered)
            logger.warning(
                "harness.eval_research job=%s dossier missing facet counters; derived from sections facets_required=%d",
                job_id,
                facets_required,
            )
            if facets_required < 1:
                # issue #935: an empty or degraded dossier (offline retrieval,
                # zero sections) has no facet signal at all. Failing the gate
                # softly routes the orchestrator into its bounded retry loop
                # and finally DEGRADED_PARTIAL_RESEARCH; raising here crashed
                # the whole phase with BusinessFailure instead.
                logger.warning(
                    "harness.eval_research job=%s empty dossier; returning failed gate for retry path",
                    job_id,
                )
                return ResearchGateResult(
                    passed=False,
                    citation_count=0,
                    gap_queries=[
                        "relevant technical evidence missing: research dossier empty; retry retrieval for papers, benchmarks, best_practices, risks"
                    ],
                )
        out = research_gate(
            facets_required=facets_required,
            facets_satisfied=facets_satisfied,
            citations=citation_urls,
            inline_refs=list(inline_refs),
            quant_metrics=int(dossier.get("quant_metrics") or 0),
        )
        gaps = list(out.gap_queries or [])
        if rejected:
            gaps.append(
                f"relevant technical evidence missing: {rejected} navigation/dictionary citations rejected; "
                "retrieve substantive papers, benchmarks, documentation or engineering reports"
            )
        logger.info(
            f"harness.eval_research job={job_id} score={out.score:.3f} passed={out.passed} "
            f"citations={len(citation_urls)} rejected={rejected} gaps={len(gaps)}"
        )
        return ResearchGateResult(
            passed=bool(out.passed),
            citation_count=len(citation_urls),
            gap_queries=gaps,
        )

    async def eval_static(self, job_id: str, compile_resp: dict[str, Any]) -> StaticGateResult:
        findings = list(compile_resp.get("findings") or compile_resp.get("diagnostics") or [])
        page_count = int(compile_resp.get("page_count") or len(compile_resp.get("slide_manifest") or []))
        diversity_ratio = float(compile_resp.get("diversity_ratio") or 1.0)
        out = static_gate(findings=findings, page_count=page_count, diversity_ratio=diversity_ratio)
        error_count = sum(
            1
            for f in findings
            if isinstance(f, dict) and (f.get("severity") == "error" or str(f.get("code") or "").startswith("E_"))
        )
        warning_count = sum(
            1
            for f in findings
            if isinstance(f, dict) and (f.get("severity") == "warning" or str(f.get("code") or "").startswith("W_"))
        )
        logger.info(
            f"harness.eval_static job={job_id} score={out.score:.3f} passed={out.passed} "
            f"errors={error_count} warnings={warning_count} blocking={len(out.blocking_slide_ids)}"
        )
        return StaticGateResult(
            passed=bool(out.passed),
            static_score=float(out.score),
            blocking_slide_ids=list(out.blocking_slide_ids or []),
            error_count=error_count,
            warning_count=warning_count,
        )

    async def eval_visual(
        self, job_id: str, renders: list[dict[str, Any]], vlm_report: dict[str, Any]
    ) -> VisualGateResult:
        # Harness visual_gate consumes page telemetry + vlm at page level.
        # Office preview records nest telemetry under "visual_telemetry";
        # flatten to harness shape.
        assessments = {
            str(item.get("slide_id")): item
            for item in (vlm_report or {}).get("slide_assessments", [])
            if isinstance(item, dict) and item.get("slide_id")
        }

        def _gate_vlm(item: dict[str, Any]) -> dict[str, Any]:
            # VlmSlideAssessment (fusion-contracts) carries
            # readability/hierarchy/alignment/density_balance + a
            # critical_defects list, while harness visual_gate expects
            # v_* dimension keys, an `overall` mean, and per-defect boolean
            # flags. Translate, or every page scores 0 and the visual loop
            # force-simplifies the whole deck.
            vlm = {
                "v_readability": float(item.get("readability") or 0.0),
                "v_hierarchy": float(item.get("hierarchy") or 0.0),
                "v_alignment": float(item.get("alignment") or 0.0),
                "v_density": float(item.get("density_balance") or 0.0),
            }
            vlm["overall"] = (
                0.35 * vlm["v_readability"]
                + 0.25 * vlm["v_hierarchy"]
                + 0.20 * vlm["v_alignment"]
                + 0.20 * vlm["v_density"]
            )
            defects = item.get("critical_defects") or []
            for defect in ("text_truncated", "element_occluded", "unreadable_contrast"):
                vlm[defect] = defect in defects
            return vlm

        pages: list[dict[str, Any]] = []
        for r in renders or []:
            page = {
                "slide_id": r.get("slide_id"),
                "telemetry": r.get("telemetry") or r.get("visual_telemetry") or {},
                "vlm": r.get("vlm") or _gate_vlm(assessments.get(str(r.get("slide_id"))) or {}),
            }
            pages.append(page)
        out = visual_gate(pages=pages)
        defects: dict[str, list[str]] = {}
        for d in out.failed_slide_defects or []:
            if not isinstance(d, dict):
                continue
            sid = str(d.get("slide_id") or "")
            if not sid:
                continue
            defects.setdefault(sid, []).extend(list(d.get("instructions") or []))
        logger.info(
            f"harness.eval_visual job={job_id} score={out.score:.3f} passed={out.passed} "
            f"slides_with_defects={len(defects)}"
        )
        return VisualGateResult(
            passed=bool(out.passed),
            visual_score=float(out.score),
            failed_slide_defects=defects,
        )
