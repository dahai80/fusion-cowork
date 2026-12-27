# issue #921: loopback service clients must not honor the system proxy.
# On macOS with an intercepting proxy, trust_env=True routes 127.0.0.1
# requests through the proxy, which strips auth headers — internal
# fusion-* calls fail with 401 while curl succeeds. The shared helper
# defaults trust_env=False; external-egress clients keep the default.

from __future__ import annotations

import inspect

import pytest

from fusion_cowork._loopback_http import loopback_async_client


@pytest.mark.asyncio
async def test_helper_defaults_trust_env_off():
    client = loopback_async_client(timeout=1.0)
    try:
        assert client._trust_env is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_helper_override_wins():
    # external egress can still opt back in explicitly
    client = loopback_async_client(trust_env=True)
    try:
        assert client._trust_env is True
    finally:
        await client.aclose()


def test_internal_service_clients_use_helper():
    # every internal fusion-* call site constructs its client through the
    # helper; external egress (deep_research, fetch_url, github, oauth,
    # mcp, ntfy) intentionally keeps httpx.AsyncClient with trust_env
    import fusion_cowork.ai.mlx_client as mlx
    import fusion_cowork.deck_pipeline.adapters.office_http as office
    import fusion_cowork.deck_pipeline.adapters.studio_http as studio
    import fusion_cowork.demand.draft as draft
    import fusion_cowork.nodes.browser.cdp_client as cdp
    import fusion_cowork.nodes.ecosystem.memory_node as memory
    import fusion_cowork.nodes.ecosystem.studio_node as studio_node
    import fusion_cowork.nodes.ecosystem.team_node as team
    import fusion_cowork.nodes.office.deck_nodes as deck_nodes
    import fusion_cowork.nodes.office.office_chat_node as office_chat
    import fusion_cowork.nodes.office.office_nodes as office_nodes
    import fusion_cowork.server.shell_registry as shell_registry
    import fusion_cowork.server.web_api as web_api

    for mod in (
        mlx,
        office,
        studio,
        draft,
        cdp,
        memory,
        studio_node,
        team,
        deck_nodes,
        office_chat,
        office_nodes,
        shell_registry,
        web_api,
    ):
        src = inspect.getsource(mod)
        assert "loopback_async_client" in src, f"{mod.__name__} must use the loopback helper"


def test_external_egress_clients_keep_trust_env():
    # sanity: user-facing egress modules untouched by the sweep
    import fusion_cowork.research.deep_research as deep_research

    src = inspect.getsource(deep_research)
    assert "loopback_async_client" not in src
    assert "httpx.AsyncClient(" in src
