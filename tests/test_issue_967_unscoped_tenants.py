# issue #967: "community" (fusion-identity registration_default_tenant, the
# public self-serve tier every site account joins) is attribution, not an
# enterprise privacy scope. Like the "default" sentinel, it must not re-close
# the privacy fence the caller explicitly opened with mode="both" — the fence
# override starved site deck dispatch of public sources on an empty private
# corpus (mirror of studio #1001).
from __future__ import annotations

import pytest

from fusion_cowork.retrieval.search import Searcher


class FakePrivateKB:
    async def search(self, query, top_k=5):
        return [{"title": "Private note", "snippet": "internal", "path": "kb://1"}]


class FakeProbe:
    async def probe(self, url):
        return True


def _public_hits(query):
    return [{"title": f"public:{query}", "url": "https://example.com/x", "source": "web"}]


@pytest.mark.asyncio
async def test_community_tenant_does_not_fence_public_leg():
    calls = []

    async def public_search(query):
        calls.append(query)
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe())
    result = await searcher.search("Huawei Ascend NPU", mode="both", tenant_id="community")
    assert calls, "public leg must run for the community placeholder tenant"
    assert result["degraded_mode"] == ""
    tiers = {hit["source_tier"] for hit in result["hits"]}
    assert "public" in tiers


@pytest.mark.asyncio
async def test_real_tenant_still_fences():
    calls = []

    async def public_search(query):
        calls.append(query)
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe())
    result = await searcher.search("internal roadmap", mode="both", tenant_id="acme-corp")
    assert not calls, "real tenant scope must keep the private-only fence"
    assert all(hit["source_tier"] == "private" for hit in result["hits"])


@pytest.mark.asyncio
async def test_attachments_fence_even_for_placeholder_tenant():
    calls = []

    async def public_search(query):
        calls.append(query)
        return _public_hits(query)

    searcher = Searcher(public_search=public_search, private_client=FakePrivateKB(), prober=FakeProbe())
    result = await searcher.search("summarize", mode="both", tenant_id="community", attachments=["secret text"])
    assert not calls, "attachment text must never reach public queries"
    assert all(hit["source_tier"] == "private" for hit in result["hits"])
