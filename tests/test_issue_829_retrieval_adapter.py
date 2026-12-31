"""Issue #829: fusion-retrieval adapter layer — dual-source isolation,
attachment privacy fence, offline degradation, arXiv cache.

Contract (from the issue):
- Searcher.search(query, mode, tenant_id) with source_tier tagged hits
- tenant/internal_only/attachments -> private-only, zero outbound public HTTP
- attachment text never concatenated into public queries (redaction + audit)
- offline: unreachable public sources -> private fallback + degraded_mode
- same public query within 1h -> cached, no re-fetch
"""

from __future__ import annotations

import pytest

from fusion_cowork.retrieval.search import Searcher


class FakePrivateKB:
    def __init__(self):
        self.calls = []

    async def search(self, query, top_k=5):
        self.calls.append(query)
        return [{"title": "Private note", "snippet": "internal resume content", "path": "kb://1"}]


class FakeProbe:
    def __init__(self, reachable=True):
        self.reachable = reachable
        self.count = 0

    async def probe(self, url):
        self.count += 1
        return self.reachable


def _public_hits(query):
    return [{"title": f"public:{query}", "url": "https://arxiv.org/x", "source": "arxiv"}]


@pytest.mark.asyncio
async def test_both_mode_fuses_tiers():
    async def public_search(query):
        return _public_hits(query)

    kb = FakePrivateKB()
    searcher = Searcher(public_search=public_search, private_client=kb, prober=FakeProbe(True))
    result = await searcher.search("transformer efficiency", mode="both")
    tiers = {hit["source_tier"] for hit in result["hits"]}
    assert tiers == {"public", "private"}
    assert result["degraded_mode"] == ""


@pytest.mark.asyncio
async def test_private_mode_never_calls_public():
    calls = []

    async def public_search(query):
        calls.append(query)
        return []

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe(True))
    result = await searcher.search("my resume", mode="private")
    assert calls == []
    assert all(hit["source_tier"] == "private" for hit in result["hits"])


@pytest.mark.asyncio
async def test_tenant_id_forces_private_only():
    calls = []

    async def public_search(query):
        calls.append(query)
        return []

    kb = FakePrivateKB()
    searcher = Searcher(public_search=public_search, private_client=kb, prober=FakeProbe(True))
    result = await searcher.search("quarterly revenue", mode="both", tenant_id="tenant-a")
    assert calls == [], "tenant-scoped search must not hit public sources"
    assert result["effective_mode"] == "private"


@pytest.mark.asyncio
async def test_internal_only_triggers_zero_outbound():
    probe = FakeProbe(True)
    calls = []

    async def public_search(query):
        calls.append(query)
        return []

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=probe)
    await searcher.search("salary bands", mode="both", internal_only=True)
    assert calls == []
    assert probe.count == 0, "no reachability probe either"


@pytest.mark.asyncio
async def test_attachment_text_redacted_from_public_query():
    seen = {}

    async def public_search(query):
        seen["q"] = query
        return _public_hits(query)

    kb = FakePrivateKB()
    attachment = "John Doe, senior kernel engineer, resume content with private phone 555-0100"
    searcher = Searcher(public_search=public_search, private_client=kb, prober=FakeProbe(True))
    result = await searcher.search(f"{attachment} kernel performance", mode="both", attachments=[attachment])
    # attachments present -> private-only fence; nothing leaked to any public call
    assert "q" not in seen
    assert all(hit["source_tier"] == "private" for hit in result["hits"])
    assert result["effective_mode"] == "private"


@pytest.mark.asyncio
async def test_redaction_strips_attachment_substring():
    async def public_search(query):
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe(True))
    redacted = searcher._redact("secret-project codename kernel perf", ["secret-project codename"])
    assert "secret-project codename" not in redacted
    assert "kernel perf" in redacted


@pytest.mark.asyncio
async def test_offline_degrades_to_private():
    calls = []

    async def public_search(query):
        calls.append(query)
        return []

    kb = FakePrivateKB()
    searcher = Searcher(public_search=public_search, private_client=kb, prober=FakeProbe(False))
    result = await searcher.search("llm evaluation", mode="both")
    assert calls == [], "unreachable public sources must not be queried"
    assert result["degraded_mode"] == "offline"
    assert result["effective_mode"] == "private"
    assert result["hits"], "private-only hits still returned"


@pytest.mark.asyncio
async def test_public_query_cached_one_hour():
    n = {"count": 0}

    async def public_search(query):
        n["count"] += 1
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe(True))
    first = await searcher.search("arxiv attention", mode="public")
    second = await searcher.search("arxiv attention", mode="public")
    assert n["count"] == 1
    assert first["hits"] == second["hits"]


@pytest.mark.asyncio
async def test_probe_result_cached():
    probe = FakeProbe(True)

    async def public_search(query):
        return []

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=probe)
    await searcher.search("q1", mode="public")
    await searcher.search("q2", mode="public")
    assert probe.count == 1, "reachability probe cached across searches"


@pytest.mark.asyncio
async def test_default_tenant_sentinel_does_not_fence():
    # "default" is the unscoped placeholder tenant identity issues to every
    # ordinary session — attribution, not an enterprise privacy scope. It
    # must NOT close the fence: the 2026-12-30 site deck run carried
    # tenant_id="default", got fenced private-only into a junk local KB and
    # produced a research dossier about evidence absence instead of the topic.
    async def public_search(query):
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe(True))
    result = await searcher.search("huawei ascend npu", mode="both", tenant_id="default")
    assert result["effective_mode"] == "both"
    tiers = {hit["source_tier"] for hit in result["hits"]}
    assert "public" in tiers


@pytest.mark.asyncio
async def test_real_tenant_still_fences():
    async def public_search(query):
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe(True))
    result = await searcher.search("internal roadmap", mode="both", tenant_id="acme-corp")
    assert result["effective_mode"] == "private"
    tiers = {hit["source_tier"] for hit in result["hits"]}
    assert tiers == {"private"}
