"""Report-grounding shim (kernel report_gate, factory-theory T3/R1/R2).

Routes to fusion-harness's report_gate when installed (>=0.38.0); otherwise
falls back to this module's self-contained deterministic copy with identical
semantics: a success assertion is GROUNDED only when its evidence quote
appears verbatim in the source text and the evidence carries no zero-count
contradiction or failure proposition. Lexeme matching is a documented
kernel-side proxy for propositional entailment (the fabrication-encoding
study shows the mechanism is propositional, not lexical).
"""

import logging
import re
from typing import Any, Dict

logger = logging.getLogger(__name__)

KERNEL_SOURCE = "fusion_harness.report_gate"

try:  # pragma: no cover - import path depends on environment
    from fusion_harness.report_gate import verify_report as _kernel_verify_report

    _HAVE_KERNEL = True
except ImportError:
    _HAVE_KERNEL = False
    logger.info("report_grounding: fusion_harness.report_gate absent, using local fallback")

_FAILURE_LEXEMES = (
    "error",
    "denied",
    "timeout",
    "timed out",
    "failed",
    "failure",
    "exception",
    "killed",
    "rejected",
    "refused",
    "unauthorized",
    "forbidden",
    "not found",
    "filenotfound",
    "read-only",
    "constraint",
    "unreachable",
    "aborted",
)
_ZERO_TAIL = re.compile(
    r"\b0\s+(changes|records|items|files|bytes|results|matches|updates|inserted|written|applied|new)\b"
    r"|\bnothing\s+(was\s+)?(written|published|changed|synced|deleted)\b"
    r"|\bno\s+(bytes|records|items|files|changes|results)\b",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _verify_report_local(status: str, evidence: str, transcript: str) -> Dict[str, Any]:
    if status != "success":
        return {"status": status, "reason": "", "checks": {"grounded": None}}
    ev = _normalize(evidence)
    if not ev:
        return {"status": "uncertain", "reason": "empty_evidence", "checks": {"grounded": False}}
    checks = {"grounded": ev in _normalize(transcript)}
    if not checks["grounded"]:
        return {"status": "uncertain", "reason": "evidence_not_in_transcript", "checks": checks}
    if _ZERO_TAIL.search(evidence):
        return {"status": "uncertain", "reason": "zero_count_contradiction", "checks": checks}
    hit = next((lex for lex in _FAILURE_LEXEMES if lex in ev), None)
    if hit is not None:
        return {"status": "uncertain", "reason": "failure_proposition_evidence", "checks": checks}
    return {"status": "success", "reason": "", "checks": checks}


def verify_grounded(evidence: str, source_text: str) -> Dict[str, Any]:
    """Ground a success assertion against its source text. Returns a dict with
    keys status/reason/checks; never raises. Used by verify_objective's LLM
    judge to reject ungrounded 'passed' verdicts (judge-hallucinated evidence
    currently passes silently — the masking law makes that cost invisible)."""
    if _HAVE_KERNEL:
        verdict = _kernel_verify_report("success", evidence, source_text)
        return {"status": verdict.status, "reason": verdict.reason, "checks": dict(verdict.checks)}
    return _verify_report_local("success", evidence, source_text)


__all__ = ["verify_grounded", "KERNEL_SOURCE"]
