"""Issue #719: NodeRegistry.snapshot/restore — fixture-safe registry state save that keeps the
kernel registry (#494) consistent. Raw `_registry` dict mutation leaves the kernel instance stale."""

import pytest

from fusion_cowork.engine.node import BaseNode, NodeRegistry, register_node


def _mock(name):
    @register_node
    class _Mock(BaseNode):
        async def execute(self, params):
            return {"ok": True}

    _Mock.name = name
    return _Mock


@pytest.fixture(autouse=True)
def _restore():
    saved = NodeRegistry.snapshot()
    yield
    NodeRegistry.restore(saved)


def test_snapshot_captures_registry_aliases_protected():
    cls = _mock("snap719_node")
    NodeRegistry.register(cls, force=True)
    snap = NodeRegistry.snapshot()
    assert "snap719_node" in snap["registry"]
    assert isinstance(snap["aliases"], dict)
    assert isinstance(snap["protected"], set)
    NodeRegistry.unregister("snap719_node")
    assert NodeRegistry.get("snap719_node") is None
    NodeRegistry.restore(snap)
    assert NodeRegistry.get("snap719_node") is cls


def test_restore_rebuilds_kernel_registry():
    cls = _mock("snap719b_node")
    NodeRegistry.register(cls, force=True)
    snap = NodeRegistry.snapshot()
    # Simulate the CI trap: official clear() empties mirror AND kernel, then a raw dict restore
    # would leave the kernel empty. restore() must rebuild both.
    NodeRegistry.clear()
    assert NodeRegistry.get("snap719b_node") is None
    NodeRegistry.restore(snap)
    assert NodeRegistry.get("snap719b_node") is cls
    # Kernel is consistent: registering a fresh class for the same name via force must succeed
    # (rebuild skip path) and the instance must come back as the new class
    cls2 = _mock("snap719b_node")
    NodeRegistry.register(cls2, force=True)
    assert NodeRegistry.get("snap719b_node") is cls2


def test_restore_preserves_aliases():
    cls = _mock("snap719c_node")
    NodeRegistry.register(cls, force=True)
    NodeRegistry.register_alias("快照719", "snap719c_node")
    snap = NodeRegistry.snapshot()
    NodeRegistry.clear()
    NodeRegistry.restore(snap)
    assert NodeRegistry.get("快照719") is cls


def test_restore_preserves_protected_names():
    cls = _mock("snap719d_node")
    NodeRegistry.register(cls, force=True)
    assert "snap719d_node" in NodeRegistry._protected_names
    snap = NodeRegistry.snapshot()
    NodeRegistry.clear()
    NodeRegistry.restore(snap)
    assert "snap719d_node" in NodeRegistry._protected_names


def test_restore_preserves_builtin_unload_protection():
    cls = _mock("snap719_builtin")
    NodeRegistry.register(cls, force=True)
    NodeRegistry.freeze_builtins(extra_names={cls.name})
    snap = NodeRegistry.snapshot()
    NodeRegistry.clear()
    NodeRegistry.restore(snap)
    NodeRegistry.unregister(cls.name)
    assert NodeRegistry.get(cls.name) is cls


def test_raw_dict_mutation_then_register_self_heals():
    # Documented trap from the issue: fixture mutates _registry directly, kernel goes stale.
    # A subsequent register must self-heal (rebuild + retry) instead of wedging the kernel.
    cls = _mock("snap719e_node")
    NodeRegistry.register(cls, force=True)
    NodeRegistry.clear()
    NodeRegistry._registry["snap719e_node"] = cls  # raw mutation, kernel stays empty
    cls2 = _mock("snap719f_node")
    NodeRegistry.register(cls2)  # kernel register of f succeeds; e still missing from kernel
    NodeRegistry.register(cls, force=True)  # force rebuild path re-syncs the kernel
    assert NodeRegistry.create("snap719e_node") is not None
    assert NodeRegistry.create("snap719f_node") is not None
