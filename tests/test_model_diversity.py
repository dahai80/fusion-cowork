# Tests for model-family diversity advisory (engine/diversity.py) and its
# wiring into Workflow.validate.
import logging

from fusion_cowork.engine.diversity import (
    DEFAULT_FAMILY,
    diversity_warnings,
    family_diversity,
    model_family,
)
from fusion_cowork.engine.node import BaseNode, NodeConfig, NodeResult, NodeStatus
from fusion_cowork.engine.workflow import Workflow


class _PlainNode(BaseNode):
    name = "plain"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS)


class TestModelFamily:
    def test_qwen_variants(self):
        assert model_family("mlx-community/Qwen3.5-4B-MLX-4bit") == "qwen"
        assert model_family("Qwen3-32B") == "qwen"

    def test_llama_inkling_mistral(self):
        assert model_family("Meta-Llama-3.1-8B-Instruct") == "llama"
        assert model_family("Inkling-2-Mini") == "inkling"
        assert model_family("mistralai/Mixtral-8x7B") == "mistral"

    def test_unknown(self):
        assert model_family("my-private-finetune-v3") == DEFAULT_FAMILY
        assert model_family("") == DEFAULT_FAMILY


class TestFamilyDiversity:
    def test_counts_and_dominant(self):
        report = family_diversity(["Qwen3-8B", "qwen3-32b", "Llama-3.1-8B"])
        assert report["families"] == {"qwen": 2, "llama": 1}
        assert report["distinct"] == 2
        assert report["dominant"] == "qwen"
        assert report["dominant_share"] == 2 / 3

    def test_empty(self):
        assert family_diversity([])["distinct"] == 0


class TestDiversityWarnings:
    def test_single_node_no_warning(self):
        assert diversity_warnings({"a": "Qwen3-8B"}) == []

    def test_single_family_warns(self, caplog):
        with caplog.at_level(logging.WARNING):
            warnings = diversity_warnings({"a": "Qwen3-8B", "b": "mlx-community/Qwen3.5-4B"})
        assert len(warnings) == 1
        assert "family 'qwen'" in warnings[0]
        assert any("model-diversity advisory" in r.message for r in caplog.records)

    def test_mixed_families_no_warning(self):
        assert diversity_warnings({"a": "Qwen3-8B", "b": "Llama-3.1-8B"}) == []

    def test_unknown_family_counts_as_one_family(self):
        # two private finetunes of unknown provenance: still one observed
        # family from the router's perspective — warn
        assert len(diversity_warnings({"a": "ft-a-v1", "b": "ft-b-v2"})) == 1


class TestWorkflowWiring:
    def _workflow_with_models(self, models):
        wf = Workflow(name="div-test")
        for i, model in enumerate(models):
            wf.add_node(_PlainNode(node_id=f"n{i + 1}", config=NodeConfig(label=f"n{i + 1}", model=model)))
        return wf

    def test_validate_warns_single_family(self, caplog):
        wf = self._workflow_with_models(["Qwen3-8B", "Qwen3-32B"])
        with caplog.at_level(logging.WARNING):
            errors = wf.validate()
        assert errors == []  # advisory only, never blocks
        assert any("model-diversity advisory" in r.message for r in caplog.records)

    def test_validate_silent_mixed_family(self, caplog):
        wf = self._workflow_with_models(["Qwen3-8B", "Llama-3.1-8B"])
        with caplog.at_level(logging.WARNING):
            wf.validate()
        assert not any("model-diversity" in r.message for r in caplog.records)
