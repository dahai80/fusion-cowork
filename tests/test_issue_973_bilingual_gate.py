"""Issue #973: topical gate must accept derived English topic terms.

Contract:
- a Chinese prompt whose evidence base is English (arXiv Ascend papers) can
  never match CJK-bigram salient terms; the researcher's derived topic_en
  Latin words are passed to the gate as extra terms so the English corpus
  can pass
- without the extra terms the gate behavior is unchanged (off-topic still
  fails) — the extra terms widen the haystack, they do not weaken it
"""

from __future__ import annotations

import pytest

from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
from fusion_cowork.deck_pipeline.ports import extra_latin_terms_from_topic

EN_CORPUS = [
    "MiniMax-H3 on Ascend NPUs: Complementary Fine-Tuning for Domain Adaptation",
    "Ascend 910B benchmark performance and energy efficiency analysis",
    "Huawei Da Vinci architecture: a survey of NPU design choices",
    "CANN software stack optimization for Ascend hardware",
]


def _dossier():
    return {
        "topic": "Huawei Ascend industry insight",
        "sections": [
            {
                "section_id": "s1",
                "facet": "papers",
                "title": "Ascend NPU evidence map",
                "content": "Da Vinci architecture, CANN stack and MindSpore ecosystem.",
            },
        ],
        "citations": [{"ref_id": "R1", "label": "Ascend paper", "url": "https://arxiv.org/abs/2601.16513"}],
    }


ZH_PROMPT = "帮我洞察华为昇腾，输出一个pptx格式报告"


def test_extra_terms_extracted_from_topic():
    assert extra_latin_terms_from_topic("Huawei Ascend NPU") == {"huawei", "ascend", "npu"}
    assert extra_latin_terms_from_topic("") == set()
    assert extra_latin_terms_from_topic("昇腾") == set()


@pytest.mark.asyncio
async def test_english_corpus_passes_for_cjk_prompt_with_topic_terms():
    h = HarnessLocalAdapter()
    out = await h.eval_research(
        "job-973",
        _dossier(),
        user_prompt=ZH_PROMPT,
        corpus_texts=EN_CORPUS,
        extra_latin_terms={"huawei", "ascend", "npu"},
    )
    assert not any("off-topic" in q for q in out.gap_queries)


@pytest.mark.asyncio
async def test_english_corpus_still_fails_without_topic_terms():
    h = HarnessLocalAdapter()
    out = await h.eval_research(
        "job-973b",
        _dossier(),
        user_prompt=ZH_PROMPT,
        corpus_texts=EN_CORPUS,
    )
    assert any("off-topic" in q for q in out.gap_queries)
