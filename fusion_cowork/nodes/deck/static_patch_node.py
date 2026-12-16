# issue #823: static gate, bounded patch rounds, and first preview render.
from __future__ import annotations

from typing import Any

from fusion_cowork.deck_pipeline.state import JobState
from fusion_cowork.engine.node import NodeCategory, NodeResult, register_node

from ._base import DeckPhaseNode


@register_node
class DeckStaticPatchNode(DeckPhaseNode):
    name = "deck_static_patch"
    display_name = "Deck static patch"
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Close static diagnostics and bounded patch retries before preview"
    icon = "deck"
    default_label = "Deck static patch"

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        return await self._execute_phase(
            inputs,
            (JobState.GATE_STATIC, JobState.PATCHING_STATIC, JobState.RENDERING_PREVIEW),
        )
