from __future__ import annotations

import copy

from fusion_cowork.deck_pipeline import (
    DeckJobState,
    DeckOrchestrator,
    JobState,
    StaticGateResult,
)
from fusion_cowork.deck_pipeline.state import SlidePatchHistory
from tests.test_issue_800_deck_pipeline import (
    FakeHarness,
    FakeOffice,
    FakeStore,
    FakeStudio,
)


def _make_state_with_slide():
    office, studio, harness, store = FakeOffice(), FakeStudio(), FakeHarness(), FakeStore()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-980", user_prompt="Build a research deck", route_mode="deep_research")
    state.deck_id = "deck-1"
    state.current_revision = 1
    state.current_ast = {"slides": [{"slide_id": "s09", "layout": "two_column_split", "title": "T"}]}
    state.deck_schema = {"theme": "tech_dark"}
    state.slide_manifest = [{"slide_id": "s09", "content_hash": "h1"}]
    state.current_pptx_uri = "pptx://rev-1"
    state.last_diagnostics = [
        {"code": "E_FONT_BELOW_FLOOR", "severity": "error", "slide_id": "s09", "message": "overflow"}
    ]
    return state, orchestrator, office, studio, harness, store


def _failed_gate():
    return StaticGateResult(passed=False, static_score=0.9, blocking_slide_ids=["s09"], error_count=1, warning_count=0)


async def test_l1_downgraded_slide_stays_patchable_when_trim_never_applied():
    # issue #980: l1_downgraded=True only means the instruction was queued.
    # If that round's ops were dropped as invalid payloads, the L1 trim never
    # ran — the slide must stay in mutable (bounded by max_slide_patches) so
    # the deterministic trim can actually resolve the overflow.
    state, orchestrator, *_ = _make_state_with_slide()
    state.slide_patch_history["s09"] = SlidePatchHistory(
        patch_count=1, seen_hashes=["h1"], last_defect_count=1, l1_downgraded=True
    )
    mutable_empty = orchestrator._evaluate_l1_downgrade(state, {"s09": ["static_error"]})
    assert mutable_empty is False
    assert state.dirty_slide_ids == ["s09"]
    assert "s09" in state.pending_l1_instructions


async def test_gate_static_never_enters_patch_with_empty_dirty():
    # issue #980: gate failed + all blocking slides excluded from mutable must
    # not reach generate_slide_patches with dirty_slide_ids=[] (studio 422).
    state, orchestrator, office, studio, harness, store = _make_state_with_slide()
    state.slide_patch_history["s09"] = SlidePatchHistory(
        patch_count=state.budget.max_slide_patches, seen_hashes=["h1"], last_defect_count=1, l1_downgraded=True
    )
    harness.static_results = [_failed_gate()]
    next_state = await orchestrator._on_gate_static(state)
    assert next_state in (JobState.DELIVERED_DEGRADED, JobState.FAILED_SAFE)
    patch_calls = [c for c in studio.calls if c[0] == "generate_slide_patches"]
    assert patch_calls == []


async def test_gate_static_rolls_back_to_best_revision_when_no_patchable_slides():
    state, orchestrator, _, _, harness, _ = _make_state_with_slide()
    state.best_revision = {"revision": 1, "pptx_uri": "pptx://best"}
    state.slide_patch_history["s09"] = SlidePatchHistory(
        patch_count=state.budget.max_slide_patches, seen_hashes=["h1"], last_defect_count=1, l1_downgraded=True
    )
    harness.static_results = [_failed_gate()]
    next_state = await orchestrator._on_gate_static(state)
    assert next_state == JobState.DELIVERED_DEGRADED
    assert "L3" in " ".join(state.degradation_flags)


async def test_oscillating_slide_gets_second_l1_patch_round_with_instruction():
    # Full round: gate fails on s09, patcher returns an invalid replace op
    # (dropped by #978 guard). The next round must still submit dirty=[s09]
    # with the L1 instruction so the deterministic trim runs.
    state, orchestrator, office, studio, harness, _ = _make_state_with_slide()
    state.slide_patch_history["s09"] = SlidePatchHistory(
        patch_count=1, seen_hashes=["h1"], last_defect_count=1, l1_downgraded=True
    )
    harness.static_results = [_failed_gate(), _failed_gate()]
    studio.patch_calls = []

    async def invalid_replace(job_id, **kwargs):
        studio.patch_calls.append(copy.deepcopy(kwargs))
        return [{"op": "replace_slide", "slide_id": "s09", "slide": {"slide_id": "s09"}}], 10

    studio.generate_slide_patches = invalid_replace
    next_state = await orchestrator._on_gate_static(state)
    assert next_state == JobState.PATCHING_STATIC
    assert state.dirty_slide_ids == ["s09"]
    assert "s09" in state.pending_l1_instructions


async def test_l1_split_insert_slide_gets_deterministic_trim():
    # run_3b89fe5813e3 (2027-01-01): the patcher executed the L1 split
    # correctly (s03 + s03_p2) but the inserted _p2 slide shipped with a
    # dense two_column_split body and failed the render font floor
    # (E_FONT_BELOW_FLOOR 6.35" > 6.1") on the next gate eval — with the
    # static patch budget already exhausted the run died L4_NO_VALID_ARTIFACT.
    # A patcher-inserted _p2 slide must meet the same deterministic trim
    # caps as the fallback trim path.
    state, orchestrator, *_ = _make_state_with_slide()
    state.current_ast = {
        "slides": [
            {"slide_id": "s03_usable_vs_missing", "layout": "two_column_split", "body": {"kind": "two_column_split"}},
        ]
    }
    dense = {
        "kind": "two_column_split",
        "left": {
            "heading": "可用证据证据证据证据证据",
            "items": [
                {"label": f"L{i}", "detail": f"细节内容明细第{i}项超出预算的长度限制用于触发截断逻辑{i}"}
                for i in range(4)
            ],
        },
        "right": {
            "heading": "缺失证据证据证据证据证据",
            "items": [
                {"label": f"R{i}", "detail": f"右列细节明细第{i}项同样超出预算长度限制用于触发截断{i}"}
                for i in range(4)
            ],
        },
    }
    operations = [
        {
            "op": "insert_after",
            "target_slide_id": "s03_usable_vs_missing",
            "slide": {
                "slide_id": "s03_usable_vs_missing_p2",
                "layout": "two_column_split",
                "title": "T",
                "body": copy.deepcopy(dense),
            },
        },
    ]
    orchestrator._enforce_l1_fallback(state, operations, ["s03_usable_vs_missing"])
    inserted = operations[0]["slide"]
    left_items = inserted["body"]["left"]["items"]
    right_items = inserted["body"]["right"]["items"]
    assert len(left_items) <= 2 and len(right_items) <= 2
    for item in left_items + right_items:
        assert len(item["detail"]) <= 24
