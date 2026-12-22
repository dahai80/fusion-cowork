import json
import logging

import pytest

# CI test envs may not install fusion-plugins-ecosystem; these tests exercise
# the cowork-side config injection contract and are meaningless without it.
pytest.importorskip("fusion_plugins_ecosystem")

from fusion_cowork.server import rpc_bridge


def test_resolve_config_explicit_wins_over_env(monkeypatch):
    from fusion_plugins_ecosystem.config import EcosystemConfig

    explicit = EcosystemConfig(default_mount_compressor=False)
    monkeypatch.setenv(
        "FUSION_PLUGIN_CONFIG",
        json.dumps({"default_mount_compressor": True}),
    )

    resolved = rpc_bridge._resolve_plugins_config(explicit)

    assert resolved is explicit


def test_resolve_config_env_json_applied(monkeypatch):
    monkeypatch.setenv(
        "FUSION_PLUGIN_CONFIG",
        json.dumps({"default_mount_compressor": False, "log_level": "DEBUG"}),
    )

    resolved = rpc_bridge._resolve_plugins_config(None)

    assert resolved.default_mount_compressor is False
    assert resolved.log_level == "DEBUG"


def test_resolve_config_env_empty_string_ignored(monkeypatch):
    monkeypatch.setenv("FUSION_PLUGIN_CONFIG", "   ")

    resolved = rpc_bridge._resolve_plugins_config(None)

    assert resolved.default_mount_compressor is True


def test_resolve_config_env_invalid_json_falls_back_with_error(monkeypatch, caplog):
    monkeypatch.setenv("FUSION_PLUGIN_CONFIG", "{not json")

    with caplog.at_level(logging.ERROR, logger="fusion_cowork.server.rpc_bridge"):
        resolved = rpc_bridge._resolve_plugins_config(None)

    assert resolved.default_mount_compressor is True
    assert any("FUSION_PLUGIN_CONFIG" in r.message for r in caplog.records)


def test_resolve_config_env_non_dict_json_falls_back_with_error(monkeypatch, caplog):
    monkeypatch.setenv("FUSION_PLUGIN_CONFIG", json.dumps([1, 2]))

    with caplog.at_level(logging.ERROR, logger="fusion_cowork.server.rpc_bridge"):
        resolved = rpc_bridge._resolve_plugins_config(None)

    assert resolved.default_mount_compressor is True
    assert any("FUSION_PLUGIN_CONFIG" in r.message for r in caplog.records)


def test_resolve_config_no_env_no_explicit_gives_defaults(monkeypatch):
    monkeypatch.delenv("FUSION_PLUGIN_CONFIG", raising=False)

    resolved = rpc_bridge._resolve_plugins_config(None)

    assert resolved.default_mount_compressor is True
    assert resolved.mcp_transport == "stdio"


def test_get_plugins_handler_passes_resolved_config(monkeypatch):
    from fusion_plugins_ecosystem.config import EcosystemConfig
    from fusion_plugins_ecosystem.jsonrpc import MCPHandler
    from fusion_plugins_ecosystem.lifecycle import PluginLifecycle
    from fusion_plugins_ecosystem.registry import PluginRegistry

    captured = {}

    class FakeHandler:
        def __init__(self, registry=None, desk=None, lifecycle=None, config=None):
            captured["config"] = config
            captured["registry"] = registry
            captured["lifecycle"] = lifecycle
            captured["desk"] = desk

    class FakeRegistry:
        def __init__(self, desk=None):
            self.desk = desk

        def register_builtin(self):
            pass

        def list(self):
            return []

    class FakeLifecycle:
        def __init__(self, registry=None):
            self.registry = registry

    class FakeDesk:
        pass

    monkeypatch.setattr(rpc_bridge, "_HANDLER", None)
    monkeypatch.setattr(rpc_bridge, "_DESK_RUNTIME", None)
    monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", None)
    monkeypatch.setattr(MCPHandler, "__init__", FakeHandler.__init__)
    monkeypatch.setattr(PluginRegistry, "__init__", FakeRegistry.__init__)
    monkeypatch.setattr(PluginRegistry, "register_builtin", FakeRegistry.register_builtin)
    monkeypatch.setattr(PluginRegistry, "list", FakeRegistry.list)
    monkeypatch.setattr(PluginLifecycle, "__init__", FakeLifecycle.__init__)
    monkeypatch.setattr(rpc_bridge, "_build_desk_runtime", lambda: FakeDesk())
    monkeypatch.delenv("FUSION_PLUGIN_CONFIG", raising=False)

    rpc_bridge.get_plugins_handler()

    assert isinstance(captured["config"], EcosystemConfig)
    assert captured["config"].default_mount_compressor is True
    assert isinstance(captured["registry"], PluginRegistry)
    assert isinstance(captured["lifecycle"], PluginLifecycle)
    assert captured["registry"].desk is captured["desk"]
    assert captured["desk"].__class__ is FakeDesk

    rpc_bridge._HANDLER = None
    rpc_bridge._DESK_RUNTIME = None
    rpc_bridge._LIFECYCLE = None
