"""Issue #977: patch payloads must validate against the strict office-api
deck body union before being sent, else one bad op 422s the whole patch
round and the pipeline rolls back to DELIVERED_DEGRADED.

Local run_6d8ca6e1588a (2027-01-01): the round-2 L1 simplify patch emitted a
two_column_split body whose pane items lacked the required `detail` field.
The orchestrator's hand-written structural mirror only checked pane headings,
so the payload passed local validation, office-api rejected the batch with
"20 validation errors ... CoverBody.kind", and the visual patch loop burned
its budget on a rejected round.
"""

from __future__ import annotations

import pytest
from fusion_contracts import validate_deck_slide_payload

from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator

VALID_TWO_COLUMN = {
    "slide_id": "s08_chart_surrogate",
    "layout": "two_column_split",
    "title": "评测失真",
    "body": {
        "kind": "two_column_split",
        "left": {
            "heading": "代理指标",
            "items": [{"label": "PPA 分数", "detail": "与流片结果存在系统性偏差"}],
        },
        "right": {
            "heading": "流片质量",
            "items": [{"label": "流片成功率", "detail": "冗长设计流程放大失真"}],
        },
    },
}


def test_contract_validator_accepts_strict_valid_slide():
    assert validate_deck_slide_payload(VALID_TWO_COLUMN) == []


def test_contract_validator_rejects_pane_item_missing_detail():
    broken = {
        **VALID_TWO_COLUMN,
        "body": {
            "kind": "two_column_split",
            "left": {"heading": "代理指标", "items": [{"label": "PPA 分数"}]},
            "right": {"heading": "流片质量"},
        },
    }
    errors = validate_deck_slide_payload(broken)
    assert any("detail" in e for e in errors)


@pytest.mark.parametrize(
    "slide",
    [
        None,
        {},
        {"slide_id": "s1", "layout": "cover", "title": "t", "body": {"kind": "two_column_split"}},
        {**VALID_TWO_COLUMN, "slide_id": "bad id!"},
        {**VALID_TWO_COLUMN, "layout": "card_grid"},
    ],
)
def test_contract_validator_rejects_malformed_slides(slide):
    assert validate_deck_slide_payload(slide) != []


def test_orchestrator_structural_check_uses_contract_validator():
    # The hand-mirror accepted pane items without `detail` (the defect that
    # 422'd run_6d8ca6e1588a); the orchestrator must now use the strict
    # contract validator so such payloads are dropped before office-api.
    broken = {
        **VALID_TWO_COLUMN,
        "body": {
            "kind": "two_column_split",
            "left": {"heading": "代理指标", "items": [{"label": "PPA 分数"}]},
            "right": {"heading": "流片质量"},
        },
    }
    assert not DeckOrchestrator._slide_structurally_valid(broken)
    assert DeckOrchestrator._slide_structurally_valid(VALID_TWO_COLUMN)
