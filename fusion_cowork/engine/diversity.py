"""Model-family diversity advisory for workflows (factory-theory T6/T7).

Family-correlated fabrication: stages served by the same model family share
the fabrication mode F, so parallel redundancy collapses to series and the
product law over stages is optimistic. Measured rates (fabrication-encoding
study): family-level fabrication probability ranges from ~0 (Inkling) to 1.0
(Qwen quiet encodings) under identical encodings.

This module extracts the model family from node model names and reports
advisory warnings when critical model-executing stages cluster on one
family. Advisory only: it never blocks a workflow.
"""

import logging
import re
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# Family tokens matched against lowercased model identifiers, most specific
# first (a hit stops the scan).
FAMILY_PATTERNS = [
    ("qwen", re.compile(r"qwen")),
    ("llama", re.compile(r"llama")),
    ("inkling", re.compile(r"inkling")),
    ("mistral", re.compile(r"mistral|mixtral")),
    ("deepseek", re.compile(r"deepseek")),
    ("glm", re.compile(r"glm|chatglm")),
    ("gpt", re.compile(r"\bgpt|openai")),
    ("claude", re.compile(r"claude|anthropic")),
    ("gemini", re.compile(r"gemini")),
    ("phi", re.compile(r"\bphi-?\d")),
    ("internlm", re.compile(r"internlm")),
    ("minimax", re.compile(r"minimax|abab")),
]

DEFAULT_FAMILY = "unknown"


def model_family(model_name: str) -> str:
    """Extract the model family token from a model identifier string."""
    text = (model_name or "").lower()
    for family, pattern in FAMILY_PATTERNS:
        if pattern.search(text):
            return family
    return DEFAULT_FAMILY


def family_diversity(models: List[str]) -> Dict[str, Any]:
    """Summarize family coverage over a list of model identifiers."""
    families = [model_family(m) for m in models]
    counts: Dict[str, int] = {}
    for fam in families:
        counts[fam] = counts.get(fam, 0) + 1
    dominant = max(counts, key=counts.get) if counts else ""
    return {
        "families": counts,
        "distinct": len([f for f in counts if f != DEFAULT_FAMILY]),
        "dominant": dominant,
        "dominant_share": (counts[dominant] / len(families)) if families else 0.0,
    }


def diversity_warnings(model_by_node: Dict[str, str]) -> List[str]:
    """Advisory warnings for a workflow's model-assigning nodes.

    Rules:
    - >=2 model nodes on ONE family: redundancy/parallel branches share the
      fabrication mode F — silence composes as series, not product (T6/T7).
    - >=3 model nodes and all on one family: stronger recommendation.
    """
    if len(model_by_node) < 2:
        return []
    report = family_diversity(list(model_by_node.values()))
    warnings = []
    if report["distinct"] <= 1 and len(model_by_node) >= 2:
        nodes = sorted(model_by_node)
        msg = (
            f"model-diversity advisory: {len(model_by_node)} model-executing nodes all resolve to "
            f"family {report['dominant']!r} ({', '.join(nodes)}); same-family stages share the "
            "fabrication mode, so parallel redundancy collapses to series and per-stage silence "
            "probability compounds — consider assigning a different model family to at least one "
            "critical stage"
        )
        warnings.append(msg)
        logger.warning("diversity: %s", msg)
    return warnings


__all__ = ["FAMILY_PATTERNS", "DEFAULT_FAMILY", "model_family", "family_diversity", "diversity_warnings"]
