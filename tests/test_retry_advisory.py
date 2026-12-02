# Tests for the retry-amplification advisory (engine/retry_advisory.py, T8)
# and its wiring into Workflow.validate.
import logging

from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeConfig, NodeResult, NodeStatus
from fusion_cowork.engine.retry_advisory import (
    is_model_executing,
    retry_amplification_warnings,
)
from fusion_cowork.engine.workflow import Workflow


class _PlainNode(BaseNode):
    name = "plain"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS)


class _AINode(_PlainNode):
    name = "ai_plain"
    category = NodeCategory.AI_PROCESSING


class TestIsModelExecuting:
    def test_agent_executor(self):
        assert is_model_executing(_PlainNode(config=NodeConfig(executor="agent")))

    def test_configured_model(self):
        assert is_model_executing(_PlainNode(config=NodeConfig(model="Qwen3-8B")))

    def test_ai_category(self):
        assert is_model_executing(_AINode())

    def test_plain_node_no(self):
        assert not is_model_executing(_PlainNode())


class TestWarnings:
    def test_no_retries_no_warning(self):
        assert retry_amplification_warnings({"a": 0, "b": 0}, has_integrity_gate=False) == []

    def test_gate_wired_no_warning(self):
        assert retry_amplification_warnings({"a": 3}, has_integrity_gate=True) == []

    def test_ungrounded_retries_warn(self, caplog):
        with caplog.at_level(logging.WARNING):
            out = retry_amplification_warnings({"a": 2, "b": 3}, has_integrity_gate=False)
        assert len(out) == 1
        assert "max_retries up to 3" in out[0]
        assert "(1-f)*q" in out[0]
        assert any("retry-advisory" in r.message for r in caplog.records)

    def test_empty_input_no_warning(self):
        assert retry_amplification_warnings({}, has_integrity_gate=False) == []


class TestWorkflowWiring:
    def _wf(self, executor="agent", retries=2):
        wf = Workflow(name="retry-test")
        wf.add_node(_PlainNode(node_id="n1", config=NodeConfig(label="n1", executor=executor, max_retries=retries)))
        return wf

    def test_validate_warns_ungrounded(self, caplog, monkeypatch):
        monkeypatch.delenv("FUSION_COWORK_REPORT_GATE", raising=False)
        wf = self._wf()
        with caplog.at_level(logging.WARNING):
            errors = wf.validate()
        assert errors == []  # advisory only, never blocks
        assert any("retry-amplification advisory" in r.message for r in caplog.records)

    def test_validate_quiet_with_gate_env(self, caplog, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        wf = self._wf()
        with caplog.at_level(logging.WARNING):
            wf.validate()
        assert not any("retry-amplification" in r.message for r in caplog.records)

    def test_validate_quiet_deterministic_node(self, caplog, monkeypatch):
        monkeypatch.delenv("FUSION_COWORK_REPORT_GATE", raising=False)
        wf = self._wf(executor="simple")
        with caplog.at_level(logging.WARNING):
            wf.validate()
        assert not any("retry-amplification" in r.message for r in caplog.records)
