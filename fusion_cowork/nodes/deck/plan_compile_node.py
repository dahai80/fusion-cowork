# issue #823: AST planning and deterministic office compilation phase.
from __future__ import annotations

from typing import Any

from fusion_cowork.deck_pipeline.state import JobState
from fusion_cowork.engine.node import NodeCategory, NodeResult, register_node

from ._base import DeckPhaseNode


@register_node
class DeckPlanCompileNode(DeckPhaseNode):
    name = "deck_plan_compile"
    display_name = "Deck plan and compile"
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Generate DeckAST and compile the first office artifact"
    icon = "deck"
    default_label = "Deck plan and compile"

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        return await self._execute_phase(inputs, (JobState.PLANNING_AST, JobState.COMPILING))
