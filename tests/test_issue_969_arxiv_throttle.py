# issue #969: parallel academic-leg queries burst arXiv and get 429. arXiv's
# API terms ask for ~1 request/3s per client — concurrent search_arxiv calls
# must serialize behind a min-interval throttle instead of bursting.
from __future__ import annotations

import time

import httpx
import pytest

import fusion_cowork.retrieval.public_sources as ps


@pytest.mark.asyncio
async def test_concurrent_arxiv_calls_serialize(monkeypatch):
    starts: list[float] = []

    class FakeResp:
        status_code = 200
        text = "<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
        content = text.encode()

        def raise_for_status(self):
            return None

    class FakeClient:
        async def get(self, url, **kwargs):
            starts.append(time.monotonic())
            await asyncio_sleep(0.01)
            return FakeResp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def asyncio_sleep(sec):
        import asyncio

        await asyncio.sleep(sec)

    def fake_client():
        return FakeClient()

    monkeypatch.setattr(ps, "_client", fake_client)
    monkeypatch.setattr(ps, "_ARXIV_MIN_INTERVAL", 0.2)

    results = await __import__("asyncio").gather(
        ps.search_arxiv("ascend 910 benchmark"),
        ps.search_arxiv("cann software stack"),
        ps.search_arxiv("mindspore performance"),
    )
    assert all(isinstance(r, list) for r in results)
    assert len(starts) == 3
    gaps = [starts[i + 1] - starts[i] for i in range(len(starts) - 1)]
    for gap in gaps:
        assert gap >= 0.18, f"arxiv requests not serialized: gaps={gaps}"


@pytest.mark.asyncio
async def test_arxiv_429_returns_empty_not_raise(monkeypatch):
    class FakeResp:
        status_code = 429
        text = ""
        content = b""

        def raise_for_status(self):
            raise httpx.HTTPStatusError("429", request=None, response=None)

    class FakeClient:
        async def get(self, url, **kwargs):
            return FakeResp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(ps, "_client", lambda: FakeClient())
    monkeypatch.setattr(ps, "_ARXIV_MIN_INTERVAL", 0.0)
    hits = await ps.search_arxiv("whatever")
    assert hits == []
