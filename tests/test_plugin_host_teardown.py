import asyncio
from types import SimpleNamespace

from fusion_cowork.server import rpc_bridge


def _fake_lifecycle(ids):
    manifests = [SimpleNamespace(id=pid) for pid in ids]
    calls = {"unload": [], "shutdown_all": 0}

    class FakeSandbox:
        async def shutdown_all(self):
            calls["shutdown_all"] += 1

    class FakeLifecycle:
        def __init__(self):
            self.registry = SimpleNamespace(list=lambda: manifests)
            self._sandbox = FakeSandbox()
            self._watcher_task = asyncio.Event()

        def unload(self, plugin_id):
            calls["unload"].append(plugin_id)

    return FakeLifecycle(), calls


def test_shutdown_plugins_noop_when_not_mounted(monkeypatch):
    monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", None)
    monkeypatch.setattr(rpc_bridge, "_HANDLER", None)

    asyncio.run(rpc_bridge.shutdown_plugins())


def test_shutdown_plugins_unloads_all_and_kills_sandbox(monkeypatch):
    lifecycle, calls = _fake_lifecycle(["p_a", "p_b"])
    monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", lifecycle)

    asyncio.run(rpc_bridge.shutdown_plugins())

    assert sorted(calls["unload"]) == ["p_a", "p_b"]
    assert calls["shutdown_all"] == 1


def test_shutdown_plugins_cancels_watcher(monkeypatch):
    lifecycle, calls = _fake_lifecycle([])

    async def _spin():
        await asyncio.sleep(3600)

    async def _scenario():
        task = asyncio.create_task(_spin())
        lifecycle._watcher_task = task
        monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", lifecycle)
        await rpc_bridge.shutdown_plugins()
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()

    asyncio.run(_scenario())


def test_shutdown_plugins_survives_unload_error(monkeypatch):
    lifecycle, calls = _fake_lifecycle(["bad", "good"])

    def _boom(plugin_id):
        calls["unload"].append(plugin_id)
        if plugin_id == "bad":
            raise RuntimeError("unload failed")

    lifecycle.unload = _boom
    monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", lifecycle)

    asyncio.run(rpc_bridge.shutdown_plugins())

    assert sorted(calls["unload"]) == ["bad", "good"]
    assert calls["shutdown_all"] == 1


def test_shutdown_plugins_idempotent(monkeypatch):
    lifecycle, calls = _fake_lifecycle(["p_a"])
    monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", lifecycle)

    async def _twice():
        await rpc_bridge.shutdown_plugins()
        await rpc_bridge.shutdown_plugins()

    asyncio.run(_twice())

    assert calls["unload"] == ["p_a"]
    assert calls["shutdown_all"] == 1


def test_shutdown_plugins_resets_mount_flag_for_rebuild(monkeypatch):
    lifecycle, calls = _fake_lifecycle([])
    monkeypatch.setattr(rpc_bridge, "_LIFECYCLE", lifecycle)
    monkeypatch.setattr(rpc_bridge, "_DEFAULTS_MOUNTED", True)

    asyncio.run(rpc_bridge.shutdown_plugins())

    assert rpc_bridge._DEFAULTS_MOUNTED is False
    assert rpc_bridge._LIFECYCLE is None
    assert rpc_bridge._HANDLER is None
