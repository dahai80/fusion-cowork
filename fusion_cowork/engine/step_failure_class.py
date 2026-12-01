"""Step-level semantic failure classification (factory-research attribution thread).

Complements engine/failure_taxonomy.py (issue #656): that module assigns ONE
run-level cause class for the public failure library at run granularity; this
module labels each FAILED STEP for per-node telemetry and the runs API.


The engine's failure signature (#545) clusters on the raw exception class
("node_type:ErrorClass") — stable but semantically blind: a JSON parse error
from an LLM judge and a JSON parse error from a config file land in the same
bucket. This module adds a deterministic semantic layer, decided with code
not tokens (no LLM call):

- timeout          — engine-level TimeoutError
- model_error      — LLM/model-serving failures: malformed model output, JSON
                     parse of model content, model client HTTP/auth errors
- spec_error       — workflow/param contract violations: missing required
                     params, invalid values, schema mismatch
- tool_error       — tool/system-level failures: exit codes, file/OS errors,
                     connection errors to non-model services
- business_failure — node declared failure itself (BusinessFailure) with no
                     more specific signal
- unknown          — fallback; never guess

Classification presupposes fail-visibility (fabrication-encoding study):
a fabricated "success" report never reaches this classifier, so the class
distribution is computed over honest failures only — a bias to note when
comparing class shares across model families.

Advisory only: classification labels the failure; it never changes run flow.
"""

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

CLASS_TIMEOUT = "timeout"
CLASS_MODEL = "model_error"
CLASS_SPEC = "spec_error"
CLASS_TOOL = "tool_error"
CLASS_BUSINESS = "business_failure"
CLASS_UNKNOWN = "unknown"

_MODEL_PATTERNS = (
    re.compile(r"\b(json|jsonl)\b.*\b(parse|decode|invalid|malformed|expecting|trailing)\b", re.I),
    re.compile(r"\b(parse|decode|invalid|malformed)\b.*\b(json|jsonl)\b", re.I),
    re.compile(r"expecting (value|property name|','|':' delimiter)", re.I),
    re.compile(r"\b(chat|completion|mlx|inference|model serving)\b.*\b(fail|error|unavailable)\b", re.I),
    re.compile(r"\b(rate.?limit|429|503|quota exceeded)\b", re.I),
    re.compile(r"\bunauthorized\b.*\b(api.?key|gateway|mlx)\b", re.I),
    re.compile(r"\bhallucinat|refus(ed|al) to (answer|respond)\b", re.I),
)
_SPEC_PATTERNS = (
    re.compile(r"\b(required|missing|must be|must not be empty|不能为空|必填)\b", re.I),
    re.compile(r"\b(invalid (param|parameter|value|argument)|schema validation|type coercion)\b", re.I),
    re.compile(r"\b(rubric|params\.|config\.)\w+\s*(required|missing|invalid)\b", re.I),
    re.compile(r"\bvalidation error\b", re.I),
)
_TOOL_PATTERNS = (
    re.compile(r"\b(exit code|nonzero exit|non-zero exit|exit status)\s*:?\s*[1-9]", re.I),
    re.compile(r"\b(filenotfound|file not found|permission denied|no such file|is a directory)\b", re.I),
    re.compile(r"\b(oserror|ioerror|disk (full|quota)|read-only file system)\b", re.I),
    re.compile(r"\b(connection refused|connection reset|name resolution|timed? ?out connecting)\b", re.I),
    re.compile(r"\b(command not found|executable not found|spawn)\b", re.I),
)


def classify_step_failure(err_class: str, error_text: Optional[str]) -> str:
    """Map (raw error class, error text) to a semantic failure class.

    err_class: the engine's raw class ("TimeoutError", "BusinessFailure",
    or an exception type name). error_text: the final error message
    (result.error / last_err). Deterministic, no LLM, never raises.
    """
    try:
        ec = (err_class or "").strip()
        text = error_text or ""
        if ec == "TimeoutError":
            return CLASS_TIMEOUT
        # most specific first: model-output patterns beat generic tool noise,
        # spec patterns beat business fallback
        if any(p.search(text) for p in _MODEL_PATTERNS):
            return CLASS_MODEL
        if any(p.search(text) for p in _SPEC_PATTERNS):
            return CLASS_SPEC
        if any(p.search(text) for p in _TOOL_PATTERNS):
            return CLASS_TOOL
        if ec == "BusinessFailure":
            return CLASS_BUSINESS
        if ec:
            # raw exception classes carry their own semantics
            if ec in ("ConnectionError", "OSError", "FileNotFoundError", "PermissionError", "SubprocessError"):
                return CLASS_TOOL
            if ec in ("ValueError", "KeyError", "TypeError", "JSONDecodeError", "SchemaError"):
                return CLASS_SPEC
            return CLASS_UNKNOWN
        return CLASS_UNKNOWN
    except Exception as e:  # pragma: no cover - defensive, classifier must never raise
        logger.warning(f"failure classification error (fallback unknown): {e}")
        return CLASS_UNKNOWN


__all__ = [
    "classify_step_failure",
    "CLASS_TIMEOUT",
    "CLASS_MODEL",
    "CLASS_SPEC",
    "CLASS_TOOL",
    "CLASS_BUSINESS",
    "CLASS_UNKNOWN",
]
