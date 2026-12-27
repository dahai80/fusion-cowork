# issue #935: deterministic external fact verification for the deck AST.
# Extracts numeric/factual claims from slide bodies and checks them against
# the retrieved source corpus (citation snippets + fetched page excerpts).
# This is evidence-side verification, not self-authored lint: a claim is
# VERIFIED only when its number appears in a source we actually retrieved.
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

MAX_EXCERPT_SOURCES = 6

# Numbers that carry factual weight: percentages, multipliers, money, big
# magnitudes with units. Pure small integers (list indices, "3 steps") are
# excluded to keep the report signal-bearing.
_CLAIM_RE = re.compile(
    r"(?<![\w.])(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:\s?%|x|倍|亿|万|亿万美元|ms|秒|GB|TB|MB|万亿次|billion|million)",
    re.IGNORECASE,
)
_NUM_normalize_RE = re.compile(r"[\s,]")


def normalize_number(token: str) -> str:
    return _NUM_normalize_RE.sub("", token).rstrip(".").lower()


def extract_claims(text: str) -> list[str]:
    return [normalize_number(match.group(0)) for match in _CLAIM_RE.finditer(text or "")]


def _iter_slide_text(slide: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("kicker", "title", "takeaway"):
        value = slide.get(key)
        if isinstance(value, str):
            parts.append(value)
    body = slide.get("body")
    if isinstance(body, dict):
        for key, value in body.items():
            if key == "kind":
                continue
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, list):
                parts.extend(str(item) for item in value if isinstance(item, (str, int, float)))
            elif isinstance(value, dict):
                parts.extend(str(v) for v in value.values() if isinstance(v, (str, int, float)))
    return " ".join(parts)


def build_corpus(dossier: dict[str, Any] | None, source_excerpts: list[dict[str, Any]] | None) -> str:
    chunks: list[str] = []
    for citation in (dossier or {}).get("citations", []):
        if isinstance(citation, dict):
            chunks.append(str(citation.get("label", "")))
            chunks.append(str(citation.get("snippet", "")))
    for excerpt in source_excerpts or []:
        if isinstance(excerpt, dict):
            chunks.append(str(excerpt.get("text", "")))
    return "\n".join(chunk for chunk in chunks if chunk)


def verify_ast(
    ast: dict[str, Any],
    dossier: dict[str, Any] | None,
    source_excerpts: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    corpus = build_corpus(dossier, source_excerpts)
    corpus_normalized = normalize_number(corpus.lower())
    slides = ast.get("slides", []) if isinstance(ast, dict) else []

    total = 0
    verified = 0
    unverified_samples: list[dict[str, str]] = []
    slide_verified_flags: dict[str, bool] = {}

    for slide in slides:
        if not isinstance(slide, dict):
            continue
        slide_id = str(slide.get("slide_id", ""))
        claims = extract_claims(_iter_slide_text(slide))
        if not claims:
            slide_verified_flags[slide_id] = True
            continue
        slide_verified = True
        for claim in dict.fromkeys(claims):
            total += 1
            if claim and claim in corpus_normalized:
                verified += 1
            else:
                slide_verified = False
                if len(unverified_samples) < 20:
                    unverified_samples.append({"slide_id": slide_id, "claim": claim})
        slide_verified_flags[slide_id] = slide_verified

    unverified = total - verified
    ratio = round(unverified / total, 4) if total else 0.0
    report = {
        "corpus_chars": len(corpus),
        "total_claims": total,
        "verified_claims": verified,
        "unverified_ratio": ratio,
        "unverified_samples": unverified_samples,
        "slide_flags": slide_verified_flags,
    }
    logger.info(
        f"deck fact verification: total={total} verified={verified} unverified_ratio={ratio}"
        f" corpus_chars={len(corpus)}"
    )
    return report


async def fetch_source_excerpts(dossier: dict[str, Any] | None) -> list[dict[str, str]]:
    # Fetch readable text excerpts for the dossier's citation URLs so the
    # fact verifier checks claims against actual page content, not just
    # search-result snippets. Bounded and failure-tolerant: one dead URL
    # never blocks the pipeline.
    from ..retrieval.public_sources import fetch_page_text

    citations = [
        citation
        for citation in (dossier or {}).get("citations", [])
        if isinstance(citation, dict) and str(citation.get("url", "")).startswith("http")
    ][:MAX_EXCERPT_SOURCES]
    if not citations:
        return []
    results = await asyncio.gather(
        *(fetch_page_text(str(citation["url"])) for citation in citations),
        return_exceptions=True,
    )
    excerpts: list[dict[str, str]] = []
    for citation, result in zip(citations, results):
        if isinstance(result, BaseException):
            logger.warning(f"source excerpt fetch failed url={citation['url'][:120]} error={result}")
            continue
        if result:
            excerpts.append({"ref_id": str(citation.get("ref_id", "")), "url": str(citation["url"]), "text": result})
    logger.info(f"source excerpts fetched: requested={len(citations)} ok={len(excerpts)}")
    return excerpts
