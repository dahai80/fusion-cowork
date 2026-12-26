# issue #921: on macOS with an intercepting system proxy, httpx clients built
# with trust_env=True route LOOPBACK requests (http://127.0.0.1:*) through the
# proxy, which strips auth headers — internal service-to-service calls then
# fail with 401 while curl succeeds. Every client in cowork that talks to a
# fusion-* service on loopback must disable env-based proxy resolution; the
# stdlib already excludes loopback, so this only removes a hazard. External
# egress (web search, fetch-url, GitHub, OAuth, ntfy) keeps trust_env=True so
# user proxies keep working.

from __future__ import annotations

import httpx


def loopback_async_client(**kwargs) -> httpx.AsyncClient:
    kwargs.setdefault("trust_env", False)
    return httpx.AsyncClient(**kwargs)
