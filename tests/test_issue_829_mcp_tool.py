"""Issue #829: MCP tool surface — fusion_retrieval_search exposed via MCP."""

from __future__ import annotations

import json

import pytest

from fusion_cowork.server.mcp_server import MCPToolRegistry


class _FakeKB:
    async def search(self, query, top_k=5):
        return [{"title": "kb hit", "snippet": query, "path": "kb://1"}]


@pytest.fixture
def server(monkeypatch):
    s = MCPToolRegistry()
    s.register_tools()
    monkeypatch.setattr(s, "_retrieval_private_client", lambda: _FakeKB())
    return s


@pytest.mark.asyncio
async def test_tool_listed_with_schema(server):
    tools = {t["name"]: t for t in server.list_tools()}
    assert "fusion_retrieval_search" in tools
    schema = tools["fusion_retrieval_search"]["inputSchema"]
    assert set(schema["properties"]) >= {"query", "mode", "tenant_id", "internal_only", "attachments", "source_kind"}


@pytest.mark.asyncio
async def test_call_private_mode_returns_tiered_hits(server):
    result = await server.call_tool(
        "fusion_retrieval_search",
        {"query": "internal note", "mode": "private"},
    )
    assert result.get("isError") is not True
    payload = json.loads(result["content"][0]["text"])
    assert payload["effective_mode"] == "private"
    assert payload["hits"][0]["source_tier"] == "private"


@pytest.mark.asyncio
async def test_call_internal_only_forces_private(server):
    result = await server.call_tool(
        "fusion_retrieval_search",
        {"query": "q", "mode": "both", "internal_only": True},
    )
    payload = json.loads(result["content"][0]["text"])
    assert payload["effective_mode"] == "private"
    assert payload["degraded_mode"] == ""


@pytest.mark.asyncio
async def test_call_requires_query(server):
    result = await server.call_tool("fusion_retrieval_search", {})
    assert result.get("isError") is True


@pytest.mark.asyncio
async def test_public_academic_search_uses_arxiv_not_bing(monkeypatch):
    calls = []

    async def _arxiv(query, max_results=4):
        calls.append(("arxiv", query, max_results))
        return [
            {
                "title": "vLLM: Efficient LLM Serving",
                "url": "https://arxiv.org/abs/2309.06180",
                "snippet": "PagedAttention serving throughput measured with real workloads.",
            }
        ]

    async def _web(query, max_results=6):
        raise AssertionError("academic retrieval must not silently use Bing")

    monkeypatch.setattr("fusion_cowork.retrieval.public_sources.search_arxiv", _arxiv)
    monkeypatch.setattr("fusion_cowork.retrieval.public_sources.search_web", _web)
    server = MCPToolRegistry()
    server.register_tools()
    monkeypatch.setattr(server, "_retrieval_private_client", lambda: None)
    result = await server.call_tool(
        "fusion_retrieval_search",
        {
            "query": "local LLM inference benchmarks",
            "mode": "public",
            "source_kind": "academic",
        },
    )
    payload = json.loads(result["content"][0]["text"])
    assert calls and calls[0][0] == "arxiv"
    assert [hit["url"] for hit in payload["hits"]] == ["https://arxiv.org/abs/2309.06180"]
