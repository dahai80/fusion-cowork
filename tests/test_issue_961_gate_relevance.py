"""Issue #961: research gate must reject off-topic corpora.

Contract:
- eval_research receives the user prompt and the retrieved corpus titles
- deterministic topical relevance: prompt salient terms (latin tokens and
  CJK bigrams) must appear in the corpus; an unrelated corpus fails the
  gate with a gap query that names the topic and demands topical retrieval
- no corpus / no prompt provided → check is skipped (backward compatible)
"""

from __future__ import annotations

import pytest

from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter as HarnessLocal


def _dossier():
    return {
        "topic": "irrelevant",
        "sections": [
            {
                "section_id": "s1",
                "facet": "papers",
                "title": "Corpus map and coverage gaps",
                "content": "The verified pool contains no directly relevant papers.",
            },
        ],
        "citations": [{"url": "https://arxiv.org/abs/1205.6363", "title": "unrelated"}],
    }


JUNK_TITLES = [
    "Superconductivity as a consequence of ordering of the electron gas",
    "Point-access simulation with fictional content (withdrawn)",
    "Gamma-semiring structures",
    "RFID indoor localization",
    "FAED metrics for tabular data generators",
]


@pytest.mark.asyncio
async def test_off_topic_corpus_fails_gate():
    h = HarnessLocal()
    out = await h.eval_research(
        "job-x",
        _dossier(),
        user_prompt="帮我洞察华为昇腾，输出一份pptx格式的洞察报告",
        corpus_texts=JUNK_TITLES,
    )
    assert out.passed is False
    assert any("华为昇腾" in q or "Ascend" in q or "topic" in q.lower() for q in out.gap_queries)


@pytest.mark.asyncio
async def test_on_topic_corpus_passes_relevance():
    h = HarnessLocal()
    dossier = _dossier()
    dossier["topic"] = "Huawei Ascend industry insight"
    dossier["sections"] = [
        {
            "section_id": "s1",
            "facet": "papers",
            "title": "Ascend NPU architecture evidence",
            "content": "Da Vinci architecture, CANN stack and MindSpore ecosystem.",
        },
    ]
    out = await h.eval_research(
        "job-y",
        dossier,
        user_prompt="帮我洞察华为昇腾（Huawei Ascend），输出一份pptx格式的洞察报告",
        corpus_texts=[
            "Huawei Ascend 910C NPU ships to mass production",
            "CANN software stack performance analysis",
            "Ascend vs NVIDIA data-center GPU comparison",
        ],
    )
    # relevance passes; the numeric gate result is unchanged by the relevance
    # leg when it passes (here it may still fail on other criteria, but the
    # gap queries must NOT contain the topical-miss message)
    assert not any("off-topic" in q for q in out.gap_queries)


@pytest.mark.asyncio
async def test_titleless_corpus_entries_judged_by_text():
    # deck source_corpus entries are page excerpts {url, text} — often with
    # no title field. The relevance haystack must see the text content.
    h = HarnessLocal()
    out = await h.eval_research(
        "job-t",
        _dossier(),
        user_prompt="帮我洞察华为昇腾（Huawei Ascend），输出一份pptx格式的洞察报告",
        corpus_texts=[
            "Huawei Ascend 910B1 NPU openPangu quantization study GPTQ AWQ",
            "",
            "CANN software stack Da Vinci architecture analysis",
        ],
    )
    assert not any("off-topic" in q for q in out.gap_queries)


@pytest.mark.asyncio
async def test_relevance_skipped_without_corpus_or_prompt():
    h = HarnessLocal()
    out = await h.eval_research("job-z", _dossier())
    assert not any("off-topic" in q for q in out.gap_queries)
