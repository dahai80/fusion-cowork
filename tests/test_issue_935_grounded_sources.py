# issue #935: real public source retrieval + deterministic fact verification.
from __future__ import annotations

import copy

import pytest

from fusion_cowork.deck_pipeline import DeckJobState, DeckOrchestrator, JobState
from fusion_cowork.deck_pipeline.verify import (
    build_corpus,
    extract_claims,
    fetch_source_excerpts,
    normalize_number,
    verify_ast,
)
from fusion_cowork.retrieval.public_sources import (
    parse_arxiv_feed,
    parse_bing_results,
    strip_html,
)

BING_HTML = """
<html><body>
<ol id="b_results">
<li class="b_algo"><h2><a href="https://example.com/rsi-strategy">RSI Trading Strategy Guide</a></h2>
<div class="b_caption"><p>A backtest of the RSI(14) strategy shows +18.4% annual return with 2.3x Sharpe.</p></div></li>
<li class="b_algo"><h2><a href="/relative?url=x">Relative link</a></h2><p>skipped</p></li>
<li class="b_algo"><h2><a href="https://other.org/paper">Another Hit</a></h2><p>Latency dropped to 420ms in production.</p></li>
</ol>
</body></html>
"""

ARXIV_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>http://arxiv.org/abs/2401.12345v2</id><title>Self-Improving Agents</title>
<summary>We report a 31% improvement on the benchmark suite.</summary>
<author><name>A. Author</name></author></entry>
</feed>
"""


def test_strip_html_removes_tags_scripts_and_collapses_whitespace():
    raw = "<html><script>evil()</script><style>.x{}</style><h1>  Title </h1><p>Body   text</p><!-- c --></html>"
    assert strip_html(raw) == "Title Body text"


def test_parse_bing_results_extracts_absolute_hits_only():
    hits = parse_bing_results(BING_HTML)
    assert len(hits) == 2
    assert hits[0]["url"] == "https://example.com/rsi-strategy"
    assert "RSI" in hits[0]["title"]
    assert "18.4%" in hits[0]["snippet"]
    assert hits[1]["url"] == "https://other.org/paper"


def test_parse_arxiv_feed_normalizes_https_and_authors():
    hits = parse_arxiv_feed(ARXIV_XML)
    assert len(hits) == 1
    assert hits[0]["url"] == "https://arxiv.org/abs/2401.12345"
    assert hits[0]["title"].startswith("A. Author")
    assert "31%" in hits[0]["snippet"]


def test_extract_claims_captures_quantified_tokens_only():
    claims = extract_claims("Return improved by 18.4%, Sharpe 2.3x, latency 420ms, over 3 steps, in 2024.")
    assert "18.4%" in claims
    assert "2.3x" in claims
    assert "420ms" in claims
    assert all(c != "2024" for c in claims)


def test_normalize_number_strips_separators_and_case():
    assert normalize_number("1,234,567.8%") == "1234567.8%"
    assert normalize_number("42X") == "42x"


def test_verify_ast_tags_verified_and_unverified_claims():
    ast = {
        "slides": [
            {
                "slide_id": "s1",
                "title": "Result",
                "body": {"kind": "kpi_grid", "items": ["+18.4% return", "2.3x Sharpe"]},
            },
            {"slide_id": "s2", "title": "Outlook", "body": {"kind": "card_grid", "text": "cost fell 77%"}},
        ]
    }
    dossier = {"citations": [{"ref_id": "R1", "label": "Backtest report 18.4% 2.3x", "url": "https://example.com/a"}]}
    excerpts = [{"ref_id": "R1", "url": "https://example.com/a", "text": "latency 420ms measured"}]
    report = verify_ast(ast, dossier, excerpts)
    assert report["corpus_chars"] > 0
    assert report["total_claims"] == 3
    assert report["verified_claims"] == 2
    assert report["unverified_ratio"] == 0.3333
    assert report["slide_flags"] == {"s1": True, "s2": False}
    assert report["unverified_samples"] == [{"slide_id": "s2", "claim": "77%"}]


def test_verify_ast_empty_corpus_reports_zero_claims():
    report = verify_ast({"slides": [{"slide_id": "s1", "title": "Intro"}]}, None, [])
    assert report["total_claims"] == 0
    assert report["corpus_chars"] == 0


def test_build_corpus_merges_citation_labels_and_excerpts():
    corpus = build_corpus(
        {"citations": [{"ref_id": "R1", "label": "paper", "url": "https://a"}]},
        [{"ref_id": "R1", "url": "https://a", "text": "body text"}],
    )
    assert "paper" in corpus and "body text" in corpus


async def test_fetch_source_excerpts_skips_non_http_and_failures(monkeypatch):
    async def fake_fetch(url, max_chars=5000):
        if "good" in url:
            return "page text with 18.4%"
        raise RuntimeError("dead")

    from fusion_cowork.retrieval import public_sources

    monkeypatch.setattr(public_sources, "fetch_page_text", fake_fetch)
    dossier = {
        "citations": [
            {"ref_id": "R1", "url": "https://good.example.com"},
            {"ref_id": "R2", "url": "https://dead.example.com"},
            {"ref_id": "R3", "url": "not-a-url"},
        ]
    }
    excerpts = await fetch_source_excerpts(dossier)
    assert len(excerpts) == 1
    assert excerpts[0]["ref_id"] == "R1"


def _pipeline_with_dossier():
    from tests.test_issue_800_deck_pipeline import FakeHarness, FakeOffice, FakeStore, FakeStudio

    office, studio, harness, store = FakeOffice(), FakeStudio(), FakeHarness(), FakeStore()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-935", user_prompt="Build a research deck")
    return state, orchestrator, studio


async def test_researching_persists_corpus_and_planning_computes_verification(monkeypatch):
    state, orchestrator, studio = _pipeline_with_dossier()
    studio.run_researcher_dossier = {
        "topic": "t",
        "sections": [],
        "citations": [{"ref_id": "R1", "label": "Report 18.4%", "url": "https://example.com/report"}],
    }

    async def fake_researcher(job_id, prompt, gap_queries=None, tenant_id=""):
        return copy.deepcopy(studio.run_researcher_dossier), 5

    async def fake_excerpts(dossier):
        return [{"ref_id": "R1", "url": "https://example.com/report", "text": "gain 18.4% and 2.3x"}]

    monkeypatch.setattr(studio, "run_researcher", fake_researcher)
    import fusion_cowork.deck_pipeline.verify as verify_mod

    monkeypatch.setattr(verify_mod, "fetch_source_excerpts", fake_excerpts)
    state.deck_schema = {"layout_budgets": {}}

    assert await orchestrator._on_researching(state) == JobState.GATE_RESEARCH
    assert state.source_corpus and state.source_corpus[0]["text"].startswith("gain")

    # grounded corpus: the AST's 18.4% claim verifies, no degradation flag

    async def fake_plan(*a, **k):
        return _ast_result()

    orchestrator._studio.plan_ast_chunked = fake_plan
    assert await orchestrator._on_planning_ast(state) == JobState.COMPILING
    assert state.verification["total_claims"] >= 1
    assert state.verification["verified_claims"] >= 1
    assert "L3_UNVERIFIED_CLAIMS_HIGH" not in state.degradation_flags


async def test_planning_flags_high_unverified_ratio_when_corpus_grounded(monkeypatch):
    state, orchestrator, studio = _pipeline_with_dossier()
    state.deck_schema = {"layout_budgets": {}}
    state.research_dossier = {"citations": [{"ref_id": "R1", "label": "Report", "url": "https://example.com/report"}]}
    state.source_corpus = [{"ref_id": "R1", "url": "https://example.com/report", "text": "unrelated text"}]

    async def fake_ast(*a, **k):
        return _ast_result()

    orchestrator._studio.plan_ast_chunked = fake_ast
    assert await orchestrator._on_planning_ast(state) == JobState.COMPILING
    assert "L3_UNVERIFIED_CLAIMS_HIGH" in state.degradation_flags
    assert state.verification["unverified_ratio"] > 0.5


def _ast_result():
    return (
        {
            "slides": [
                {
                    "slide_id": "s1",
                    "title": "Results",
                    "body": {"kind": "kpi_grid", "items": ["+18.4% return", "2.3x Sharpe", "420ms", "31% uplift"]},
                }
            ]
        },
        10,
    )


async def test_private_kb_client_failure_does_not_break_retrieval(monkeypatch):
    # issue #935: KBClient.search requires kb_id; the adapter must translate
    # and swallow private-leg failures so the public response survives.
    from fusion_cowork.server.mcp_server import MCPToolRegistry

    class _BrokenKB:
        async def search(self, *args, **kwargs):
            raise TypeError("KBClient.search() missing 1 required positional argument: 'query'")

    import fusion_cowork.ai.mlx_client as mlx_mod

    monkeypatch.setattr(mlx_mod, "KBClient", lambda *a, **k: _BrokenKB())
    server = MCPToolRegistry.__new__(MCPToolRegistry)
    client = MCPToolRegistry._retrieval_private_client(server)
    assert client is not None
    assert await client.search("any query") == []


@pytest.mark.asyncio
async def test_private_client_adapter_exposes_search_contract(monkeypatch):
    # Searcher calls `await client.search(query)`; the KB adapter must expose
    # that exact shape (a bare async function caused AttributeError in prod).
    from fusion_cowork.server.mcp_server import MCPToolRegistry

    seen = {}

    class _KB:
        async def search(self, kb_id, query, top_k=5):
            seen["args"] = (kb_id, query, top_k)
            return [{"title": "kb hit", "url": "kb://x", "snippet": "s"}]

    import fusion_cowork.ai.mlx_client as mlx_mod

    monkeypatch.setattr(mlx_mod, "KBClient", lambda *a, **k: _KB())
    server = MCPToolRegistry.__new__(MCPToolRegistry)
    client = MCPToolRegistry._retrieval_private_client(server)
    hits = await client.search("q1")
    assert hits and hits[0]["title"] == "kb hit"
    assert seen["args"][0] == "default"


@pytest.mark.asyncio
async def test_tenant_public_fallback_opt_in(monkeypatch):
    # Fence stays hard by default; with FUSION_RETRIEVAL_TENANT_PUBLIC_FALLBACK=1
    # an empty private tier may fall back to public sources (query text only).
    from fusion_cowork.retrieval.search import Searcher

    async def _public(query):
        return [{"title": "web", "url": "https://x", "snippet": "s"}]

    class _EmptyKB:
        async def search(self, query):
            return []

    monkeypatch.setenv("FUSION_RETRIEVAL_TENANT_PUBLIC_FALLBACK", "1")
    searcher = Searcher(public_search=_public, private_client=_EmptyKB())
    out = await searcher.search("quantify vllm gains", mode="both", tenant_id="community")
    assert [h["source_tier"] for h in out["hits"]] == ["public"]
    assert out["degraded_mode"] == "tenant_public_fallback"

    monkeypatch.delenv("FUSION_RETRIEVAL_TENANT_PUBLIC_FALLBACK")
    searcher2 = Searcher(public_search=_public, private_client=_EmptyKB())
    out2 = await searcher2.search("q", mode="both", tenant_id="community")
    assert out2["hits"] == []
    assert out2["degraded_mode"] == ""


@pytest.mark.asyncio
async def test_tenant_public_fallback_never_runs_for_attachments():
    # Attachment content must never leak: fallback is skipped when
    # attachments are present, even with the opt-in enabled.
    from fusion_cowork.retrieval.search import Searcher

    public_calls = []

    async def _public(query):
        public_calls.append(query)
        return []

    class _EmptyKB:
        async def search(self, query):
            return []

    import os

    os.environ["FUSION_RETRIEVAL_TENANT_PUBLIC_FALLBACK"] = "1"
    try:
        searcher = Searcher(public_search=_public, private_client=_EmptyKB())
        out = await searcher.search("q", mode="both", tenant_id="t", attachments=["secret doc text"])
        assert out["hits"] == []
        assert public_calls == []
    finally:
        os.environ.pop("FUSION_RETRIEVAL_TENANT_PUBLIC_FALLBACK", None)


async def test_eval_research_empty_dossier_returns_failed_gate_not_raise():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter

    gate = await HarnessLocalAdapter().eval_research("job-935", {"sections": [], "citations": [], "degraded": True})
    assert gate.passed is False
    assert gate.gap_queries
