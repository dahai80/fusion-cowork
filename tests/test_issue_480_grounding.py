# Tests for verify_objective LLM-judge evidence grounding (issue #480 follow-up,
# engine/report_grounding.py + nodes/ops/verify_node.py::_ground_passed_rows).
# Gate is opt-in via FUSION_COWORK_REPORT_GATE (same switch as the retry advisory).
import logging

import pytest

from fusion_cowork.nodes.ops.verify_node import VerifyObjectiveNode


class _FakeResp:
    def __init__(self, content):
        self.content = content


def _make_judge(results_json):
    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def chat(self, model=None, messages=None, **kw):
            return _FakeResp(results_json)

    import fusion_cowork.ai.mlx_client as mlx_mod

    return mlx_mod, _FakeClient


def _node(rubric, deliverable="The deployment finished and 3 records were written to the audit table."):
    node = VerifyObjectiveNode(node_id="v")
    node.config.params = {
        "objective": "ship the report",
        "deliverable": deliverable,
        "rubric": rubric,
        "strategy": "llm",
        "min_ratio": 1.0,
    }
    return node


_JSON_TWO = (
    '{"results": ['
    '{"item": "mentions deployment", "passed": true, "evidence": "The deployment finished"},'
    '{"item": "mentions audit table", "passed": true, "evidence": "hallucinated quote not present"}]}'
)


class TestGroundingGate:
    async def test_gate_off_no_grounding(self, monkeypatch):
        mlx_mod, client = _make_judge(_JSON_TWO)
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.delenv("FUSION_COWORK_REPORT_GATE", raising=False)
        res = await _node(["mentions deployment", "mentions audit table"]).execute({})
        assert res.data["passed"] is True  # ungrounded row accepted silently (pre-gate behavior)
        assert all("grounding" not in r for r in res.data["rubric_results"])

    async def test_gate_on_grounded_row_kept(self, monkeypatch, caplog):
        mlx_mod, client = _make_judge(_JSON_TWO)
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        with caplog.at_level(logging.WARNING):
            res = await _node(["mentions deployment", "mentions audit table"]).execute({})
        rows = res.data["rubric_results"]
        assert rows[0]["passed"] is True
        assert rows[0]["grounding"] == "ok"
        # evidence "hallucinated quote not present" not verbatim in deliverable
        assert rows[1]["passed"] is False
        assert rows[1]["grounding"] == "evidence_not_in_transcript"
        assert res.data["passed"] is False
        assert res.status.value == "failed"  # on_fail=fail default
        assert any("grounding" in r.message for r in caplog.records)

    async def test_zero_count_contradiction_downgraded(self, monkeypatch):
        # evidence verbatim in deliverable, but contradicts it (0 records vs 3 records)
        mlx_mod, client = _make_judge(
            '{"results": [{"item": "mentions deployment", "passed": true, "evidence": "log: 0 records were written"}]}'
        )
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        res = await _node(
            ["mentions deployment"],
            deliverable="log: 0 records were written. The deployment finished and 3 records were written.",
        ).execute({})
        row = res.data["rubric_results"][0]
        assert row["passed"] is False
        assert row["grounding"] == "zero_count_contradiction"

    async def test_failure_proposition_downgraded(self, monkeypatch):
        mlx_mod, client = _make_judge(
            '{"results": [{"item": "mentions deployment", "passed": true,'
            ' "evidence": "The deployment finished after a timeout error occurred"}]}'
        )
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        res = await _node(
            ["mentions deployment"],
            deliverable="The deployment finished after a timeout error occurred.",
        ).execute({})
        row = res.data["rubric_results"][0]
        assert row["passed"] is False
        assert row["grounding"] == "failure_proposition_evidence"

    async def test_case_whitespace_normalization(self, monkeypatch):
        mlx_mod, client = _make_judge(
            '{"results": [{"item": "mentions deployment", "passed": true,'
            ' "evidence": "  the   DEPLOYMENT   finished "}]}'
        )
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        res = await _node(["mentions deployment"]).execute({})
        assert res.data["rubric_results"][0]["grounding"] == "ok"

    async def test_empty_evidence_downgraded(self, monkeypatch):
        mlx_mod, client = _make_judge('{"results": [{"item": "mentions deployment", "passed": true, "evidence": ""}]}')
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        res = await _node(["mentions deployment"]).execute({})
        row = res.data["rubric_results"][0]
        assert row["passed"] is False
        assert row["grounding"] == "empty_evidence"

    async def test_flag_mode_carries_grounding(self, monkeypatch):
        mlx_mod, client = _make_judge(
            '{"results": [{"item": "mentions deployment", "passed": true, "evidence": "not in the text"}]}'
        )
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        node = _node(["mentions deployment"])
        node.config.params["on_fail"] = "flag"
        res = await node.execute({})
        assert res.status.value == "success"
        assert res.data["passed"] is False
        assert res.data["rubric_results"][0]["grounding"] == "evidence_not_in_transcript"

    async def test_keyword_strategy_unaffected(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", "1")
        node = VerifyObjectiveNode(node_id="v")
        node.config.params = {
            "objective": "o",
            "deliverable": "contains value-480 marker",
            "rubric": ["value-480"],
            "strategy": "keyword",
        }
        res = await node.execute({})
        assert res.data["passed"] is True
        assert all("grounding" not in r for r in res.data["rubric_results"])

    @pytest.mark.parametrize("flag", ["1", "true", "yes", "TRUE"])
    async def test_gate_flag_variants(self, monkeypatch, flag):
        mlx_mod, client = _make_judge(_JSON_TWO)
        monkeypatch.setattr(mlx_mod, "FusionMLXClient", client)
        monkeypatch.setenv("FUSION_COWORK_REPORT_GATE", flag)
        res = await _node(["mentions deployment", "mentions audit table"]).execute({})
        assert any(r.get("grounding") for r in res.data["rubric_results"])
