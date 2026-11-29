import json
from types import SimpleNamespace

import pytest

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeConfig, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow
from fusion_cowork.trajectory.compile import compile_workflow
from fusion_cowork.trajectory.prune import (
    prune_unexecuted_enabled,
    prune_unexecuted_steps,
)

# CLAIM: verified by tests/test_plan_prune.py

STEPS = [
    {"node_name": "risk_probe", "status": "success", "output_data": {"risk": 8}, "error": ""},
    {"node_name": "sink", "status": "success", "output_data": {"done": True}, "error": ""},
]


class _Producer(BaseNode):
    name = "risk_probe"
    display_name = "risk probe"
    category = NodeCategory.IO
    description = "test: emits a risk value"
    icon = "T"
    default_label = "risk probe"

    def __init__(self, node_id: str = "", config: NodeConfig = None):
        super().__init__(node_id=node_id, config=config or NodeConfig())

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"risk": 8})


class _Sink(BaseNode):
    name = "sink"
    display_name = "sink"
    category = NodeCategory.IO
    description = "test: records it ran"
    icon = "T"
    default_label = "sink"

    def __init__(self, node_id: str = "", config: NodeConfig = None):
        super().__init__(node_id=node_id, config=config or NodeConfig())

    async def execute(self, inputs: dict) -> NodeResult:
        return NodeResult(status=NodeStatus.SUCCESS, data={"done": True})


def _make_factory():
    def create_node(name: str) -> BaseNode:
        if name == "risk_probe":
            return _Producer()
        if name == "sink":
            return _Sink()
        raise ValueError(f"unknown node: {name}")

    return create_node


@pytest.fixture(autouse=True)
def _reset_env(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_PLAN_PRUNE", raising=False)
    yield


class TestEnabled:
    def test_default_off(self):
        assert prune_unexecuted_enabled() is False

    def test_on_variants(self, monkeypatch):
        for v in ("1", "true", "ON", "yes"):
            monkeypatch.setenv("FUSION_COWORK_PLAN_PRUNE", v)
            assert prune_unexecuted_enabled() is True
        monkeypatch.setenv("FUSION_COWORK_PLAN_PRUNE", "0")
        assert prune_unexecuted_enabled() is False


class TestPrune:
    def test_unsatisfiable_condition_dropped(self):
        evidence = [
            {"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}},
            {"node": "sink", "id": "n_sink", "output": {"done": True}},
        ]
        plan = {
            "steps": [
                {"node": "risk_probe"},
                {"node": "sink", "when": {"var": "risk_probe.risk", "gte": 99}},
            ]
        }
        out = prune_unexecuted_steps(plan, evidence)
        assert [s["node"] for s in out["steps"]] == ["risk_probe"]

    def test_satisfied_condition_kept(self):
        evidence = [{"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}}]
        plan = {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk", "gte": 5}}]}
        out = prune_unexecuted_steps(plan, evidence)
        assert [s["node"] for s in out["steps"]] == ["sink"]

    def test_source_missing_kept(self):
        evidence = [{"node": "other", "id": "n_other", "output": {"x": 1}}]
        plan = {"steps": [{"node": "sink", "when": {"var": "ghost.risk", "gte": 1}}]}
        out = prune_unexecuted_steps(plan, evidence)
        assert [s["node"] for s in out["steps"]] == ["sink"]

    def test_path_missing_kept(self):
        evidence = [{"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}}]
        plan = {"steps": [{"node": "sink", "when": {"var": "risk_probe.absent", "gte": 1}}]}
        out = prune_unexecuted_steps(plan, evidence)
        assert [s["node"] for s in out["steps"]] == ["sink"]

    def test_no_comparison_operator_kept(self):
        evidence = [{"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}}]
        plan = {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk"}}]}
        out = prune_unexecuted_steps(plan, evidence)
        assert [s["node"] for s in out["steps"]] == ["sink"]

    def test_lte_eq_neq_operators(self):
        evidence = [{"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}}]
        assert [
            s["node"]
            for s in prune_unexecuted_steps(
                {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk", "lte": 9}}]}, evidence
            )["steps"]
        ] == ["sink"]
        assert [
            s["node"]
            for s in prune_unexecuted_steps(
                {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk", "lte": 7}}]}, evidence
            )["steps"]
        ] == []
        assert [
            s["node"]
            for s in prune_unexecuted_steps(
                {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk", "eq": 8}}]}, evidence
            )["steps"]
        ] == ["sink"]
        assert [
            s["node"]
            for s in prune_unexecuted_steps(
                {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk", "eq": 9}}]}, evidence
            )["steps"]
        ] == []
        assert [
            s["node"]
            for s in prune_unexecuted_steps(
                {"steps": [{"node": "sink", "when": {"var": "risk_probe.risk", "neq": 9}}]}, evidence
            )["steps"]
        ] == ["sink"]

    def test_instance_id_source_resolved(self):
        evidence = [{"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}}]
        plan = {"steps": [{"node": "sink", "when": {"var": "n_risk_probe.risk", "gte": 9}}]}
        out = prune_unexecuted_steps(plan, evidence)
        assert out["steps"] == []

    def test_idempotent_and_malformed_input(self):
        assert prune_unexecuted_steps({}, []) == {}
        assert prune_unexecuted_steps({"steps": []}, []) == {"steps": []}
        plan = {"steps": [{"node": "risk_probe"}, {"node": "sink", "when": {"var": "risk_probe.risk", "gte": 99}}]}
        evidence = [{"node": "risk_probe", "id": "n_risk_probe", "output": {"risk": 8}}]
        once = prune_unexecuted_steps(plan, evidence)
        assert prune_unexecuted_steps(once, evidence) == once


class TestCompileIntegration:
    async def test_pruned_step_not_compiled_when_enabled(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_PLAN_PRUNE", "1")

        class _Stub:
            async def chat(self, model, messages, temperature=0.0, max_tokens=0, **kw):
                plan = {
                    "steps": [
                        {"node": "risk_probe"},
                        {"node": "sink", "when": {"var": "risk_probe.risk", "gte": 99}},
                    ]
                }
                return SimpleNamespace(content=json.dumps(plan))

        wf = Workflow(name="pruned")
        plan, ids = await compile_workflow(STEPS, _Stub(), _make_factory(), wf)
        assert [s["node"] for s in plan["steps"]] == ["risk_probe"]
        assert len(ids) == 1

    async def test_default_off_keeps_dead_step(self, monkeypatch):
        monkeypatch.delenv("FUSION_COWORK_PLAN_PRUNE", raising=False)

        class _Stub:
            async def chat(self, model, messages, temperature=0.0, max_tokens=0, **kw):
                plan = {
                    "steps": [
                        {"node": "risk_probe"},
                        {"node": "sink", "when": {"var": "risk_probe.risk", "gte": 99}},
                    ]
                }
                return SimpleNamespace(content=json.dumps(plan))

        wf = Workflow(name="unpruned")
        plan, ids = await compile_workflow(STEPS, _Stub(), _make_factory(), wf)
        assert len(plan["steps"]) == 2
        assert len(ids) == 2
