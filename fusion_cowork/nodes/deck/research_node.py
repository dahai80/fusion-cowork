# issue #823: research and deterministic research-gate retry loop.
from __future__ import annotations

from typing import Any

from fusion_cowork.deck_pipeline.state import JobState
from fusion_cowork.engine.node import NodeCategory, NodeResult, register_node

from ._base import DeckPhaseNode


@register_node
class DeckResearchNode(DeckPhaseNode):
    name = "deck_research"
    display_name = "Deck research"
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Run researcher and close bounded research gate retries"
    icon = "deck"
    default_label = "Deck research"

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        return await self._execute_phase(inputs, (JobState.RESEARCHING, JobState.GATE_RESEARCH))
