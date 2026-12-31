import asyncio

from fusion_cowork.retrieval import public_sources as ps


def test_client_kwargs_use_proxy_when_env_set(monkeypatch):
    monkeypatch.setenv("FUSION_RETRIEVAL_PROXY", "http://127.0.0.1:7897")
    kwargs = ps._client_kwargs()
    assert kwargs["proxy"] == "http://127.0.0.1:7897"
    assert kwargs["trust_env"] is False


def test_client_kwargs_no_proxy_by_default(monkeypatch):
    monkeypatch.delenv("FUSION_RETRIEVAL_PROXY", raising=False)
    kwargs = ps._client_kwargs()
    assert "proxy" not in kwargs
    assert kwargs["trust_env"] is False


def test_arxiv_request_uses_dedicated_long_timeout(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200
        text = "<feed></feed>"
        content = b"<feed></feed>"

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None, timeout=None):
            captured["timeout"] = timeout
            return FakeResp()

    monkeypatch.setattr(ps, "_client", lambda: FakeClient())
    monkeypatch.setattr(ps, "_arxiv_lock", None)
    monkeypatch.setattr(ps, "_ARXIV_MIN_INTERVAL", 0.0)

    async def main():
        return await ps.search_arxiv("ascend", max_results=2)

    result = asyncio.run(main())
    assert captured["timeout"] >= ps._ARXIV_TIMEOUT >= 20.0
    assert isinstance(result, list)
