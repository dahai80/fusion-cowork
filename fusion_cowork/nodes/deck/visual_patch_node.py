# issue #823: visual QA and bounded visual patch loop through terminal state.
from __future__ import annotations

from typing import Any

from fusion_cowork.deck_pipeline.state import JobState
from fusion_cowork.engine.node import NodeCategory, NodeResult, register_node

from ._base import DeckPhaseNode


@register_node
class DeckVisualPatchNode(DeckPhaseNode):
    name = "deck_visual_patch"
    display_name = "Deck visual patch"
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Close visual QA and bounded visual patch retries"
    icon = "deck"
    default_label = "Deck visual patch"

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        return await self._execute_phase(
            inputs,
            (
                JobState.RENDERING_PREVIEW,
                JobState.VISUAL_REVIEW,
                JobState.PATCHING_VISUAL,
                JobState.GATE_STATIC,
                JobState.PATCHING_STATIC,
            ),
        )
