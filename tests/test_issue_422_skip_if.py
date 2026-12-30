"""issue #422: historical project comparison (match node) base primitives — data-driven conditional skip skip_if.

Verdict branch routing needs engine support: when an upstream node's output (e.g. match verdict=extend)
matches all node.config.skip_if conditions, this node records SKIPPED — not executed, not admitted into permission/HITL.
"""

from __future__ import annotations

from fusion_cowork.engine.node import (
    BaseNode,
    NodeCategory,
    NodeRegistry,
    NodeResult,
    NodeStatus,
    register_node,
)
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, _resolve_data_path, _skip_if_hit


@register_node
class _EmitNode(BaseNode):
    name = "_t422_emit"
    display_name = "emit"
    category = NodeCategory.LOGIC

    def get_params_schema(self):
        return {"type": "object", "properties": {"verdict": {"type": "string"}, "score": {"type": "number"}}}

    async def execute(self, inputs):
        import asyncio

        await asyncio.sleep(0.02)
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"verdict": str(self.config.params.get("verdict", "new")), "score": 0.87, "gaps": ["pay"]},
            summary="emitted",
        )


@register_node
class _BoomNode(BaseNode):
    name = "_t422_boom"
    display_name = "boom"
    category = NodeCategory.LOGIC

    async def execute(self, inputs):
        raise AssertionError("must not execute when skip_if hits")


def _wf(verdict: str, skip_cfg: dict | list) -> Workflow:
    wf = Workflow(name="t422")
    a = NodeRegistry.create("_t422_emit", node_id="m1")
    a.config.params = {"verdict": verdict}
    b = NodeRegistry.create("_t422_boom", node_id="down1")
    b.config.skip_if = skip_cfg
    wf.add_node(a)
    wf.add_node(b)
    wf.connect("m1", "down1")
    return wf


class TestSkipIfPrimitive:
    def test_resolve_data_path(self):
        assert _resolve_data_path({"a": {"b": 1}}, "a.b") == 1
        assert _resolve_data_path({"a": 1}, "a.b.c") is None
        assert _resolve_data_path({}, "") is None

    def test_skip_if_hit_descriptions(self):
        assert _skip_if_hit([{"path": "verdict", "equals": "new"}], {}, {"verdict": "new"})
        assert not _skip_if_hit([{"path": "verdict", "equals": "new"}], {}, {"verdict": "extend"})
        assert _skip_if_hit([{"path": "verdict", "in": ["extend", "base"]}], {}, {"verdict": "base"})
        assert not _skip_if_hit([{"path": "verdict", "in": ["extend"]}], {}, {"verdict": "new"})
        assert _skip_if_hit([{"path": "x", "not_in": ["new"]}], {}, {})
        # source points at an upstream node's output; missing upstream output = condition not met (fail-closed, no accidental skip)
        assert not _skip_if_hit([{"source": "m1", "path": "verdict", "equals": "new"}], {}, {})
        assert _skip_if_hit([{"source": "m1", "path": "verdict", "equals": "new"}], {"m1": {"verdict": "new"}}, {})
        # multiple conditions must all match
        assert not _skip_if_hit(
            [{"path": "verdict", "equals": "new"}, {"path": "score", "equals": 0.9}],
            {},
            {"verdict": "new", "score": 0.87},
        )

    async def test_engine_skips_on_verdict(self):
        engine = WorkflowEngine()
        res = await engine.execute(_wf("new", [{"source": "m1", "path": "verdict", "equals": "new"}]))
        steps = {s.node_id: s for s in res.steps}
        assert steps["m1"].status.value == "success"
        assert steps["down1"].status.value == "skipped"
        assert "skip_if" in (steps["down1"].summary or "")

    async def test_engine_runs_when_condition_misses(self):
        engine = WorkflowEngine()
        wf = _wf("extend", [{"source": "m1", "path": "verdict", "equals": "new"}])
        res = await engine.execute(wf)
        steps = {s.node_id: s for s in res.steps}
        assert steps["down1"].status.value == "failed"  # condition missed, executed and raised

    def test_skip_if_any_form_is_or_semantics(self):
        # issue #962: gate_research must skip on (direct_authoring OR research FAILED_SAFE).
        # list form = AND; {"any": [...]} form = OR (hit when at least one condition matches).
        any_cfg = {
            "any": [
                {"path": "verdict", "equals": "new"},
                {"path": "score", "equals": 0.9},
            ]
        }
        assert _skip_if_hit(any_cfg, {}, {"verdict": "extend", "score": 0.87}) == ""
        assert _skip_if_hit(any_cfg, {}, {"verdict": "new", "score": 0.87})
        assert _skip_if_hit(any_cfg, {}, {"verdict": "extend", "score": 0.9})
        assert _skip_if_hit(any_cfg, {}, {"verdict": "new", "score": 0.9})
        # source-qualified conditions work inside "any"; missing upstream output = no hit (fail-closed)
        src_cfg = {
            "any": [
                {"source": "m1", "path": "verdict", "equals": "new"},
                {"path": "score", "equals": 0.9},
            ]
        }
        assert not _skip_if_hit(src_cfg, {}, {"verdict": "extend", "score": 0.87})
        assert _skip_if_hit(src_cfg, {"m1": {"verdict": "new"}}, {"verdict": "extend", "score": 0.87})

    async def test_engine_skips_on_any_form(self):
        engine = WorkflowEngine()
        wf = _wf(
            "extend",
            {
                "any": [
                    {"source": "m1", "path": "verdict", "equals": "new"},
                    {"source": "m1", "path": "score", "equals": 0.87},
                ]
            },
        )
        res = await engine.execute(wf)
        steps = {s.node_id: s for s in res.steps}
        assert steps["m1"].status.value == "success"
        assert steps["down1"].status.value == "skipped"

    async def test_skip_if_any_form_survives_roundtrip(self):
        cfg = {"any": [{"source": "m1", "path": "verdict", "equals": "new"}]}
        wf2 = Workflow.from_dict(_wf("new", cfg).to_dict())
        assert wf2.nodes["down1"].config.skip_if == cfg

    async def test_skip_if_survives_roundtrip(self):
        wf = _wf("new", [{"source": "m1", "path": "verdict", "equals": "new"}])
        wf2 = Workflow.from_dict(wf.to_dict())
        assert wf2.nodes["down1"].config.skip_if == [{"source": "m1", "path": "verdict", "equals": "new"}]

    async def test_skipped_node_not_permission_gated(self):
        # skip happens before the permission check — a high-risk node hitting skip_if produces no HITL pause
        from fusion_cowork.engine.permission_manager import PermissionManager

        engine = WorkflowEngine(permission_manager=PermissionManager(), hitl_pause=True)
        wf = _wf("new", [{"source": "m1", "path": "verdict", "equals": "new"}])
        wf.nodes["down1"].name = "shell_exec"  # high-risk
        res = await engine.execute(wf)
        steps = {s.node_id: s for s in res.steps}
        assert steps["down1"].status.value == "skipped"
        assert res.status.value == "success"


@register_node
class _EchoNode(BaseNode):
    name = "_t422_echo"
    display_name = "echo"
    category = NodeCategory.LOGIC

    async def execute(self, inputs):
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"value": str(self.config.params.get("value", ""))},
            summary="echoed",
        )


def _reverdict_wf() -> Workflow:
    wf = Workflow(name="t422-reverdict")
    a = NodeRegistry.create("_t422_emit", node_id="m1")
    a.config.params = {"verdict": "extend"}
    b = NodeRegistry.create("_t422_echo", node_id="sink")
    b.config.params = {"value": "${step.m1.verdict}"}
    wf.add_node(a)
    wf.add_node(b)
    wf.connect("m1", "sink")
    return wf


class TestOverrideOutputDirective:
    async def test_override_output_flows_downstream(self):
        # issue #422 overturn: overwrite an executed node's output; downstream ${step.<id>.<path>} interpolation picks up the new value
        import asyncio

        engine = WorkflowEngine()
        wf = _reverdict_wf()
        task = asyncio.create_task(engine.execute(wf, execution_id="exec-ov1"))
        await asyncio.sleep(0.01)
        assert engine.pause("exec-ov1") is True
        await asyncio.sleep(0.1)
        assert engine.is_paused("exec-ov1") is True

        assert engine.add_directive(
            "exec-ov1", {"action": "override_output", "node_id": "m1", "merge": {"verdict": "new"}}
        )
        engine.resume("exec-ov1")
        res = await asyncio.wait_for(task, timeout=5)
        steps = {s.node_id: s for s in res.steps if not s.user_correction}
        assert steps["sink"].output_data["value"] == "new"
        markers = [s for s in res.steps if s.user_correction]
        assert len(markers) == 1
        assert "覆盖输出" in (markers[0].summary or "")  # i18n: user-facing

    async def test_override_output_before_target_executed_ignored(self):
        import asyncio

        engine = WorkflowEngine()
        wf = _reverdict_wf()
        task = asyncio.create_task(engine.execute(wf, execution_id="exec-ov2"))
        await asyncio.sleep(0.01)
        assert engine.pause("exec-ov2") is True
        await asyncio.sleep(0.1)
        # target sink not executed — overwrite rejected (fail-closed, downstream keeps the original value, no correction marker recorded)
        assert engine.add_directive(
            "exec-ov2", {"action": "override_output", "node_id": "sink", "merge": {"verdict": "new"}}
        )
        engine.resume("exec-ov2")
        res = await asyncio.wait_for(task, timeout=5)
        steps = {s.node_id: s for s in res.steps if not s.user_correction}
        assert steps["sink"].output_data["value"] == "extend"
        assert not [s for s in res.steps if s.user_correction]

    async def test_override_output_requires_merge_dict(self):
        engine = WorkflowEngine()
        assert engine.add_directive("missing", {"action": "override_output", "node_id": "m1"}) is False
