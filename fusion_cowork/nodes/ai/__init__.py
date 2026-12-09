"""Fusion-Cowork AI nodes — call the fusion-mlx local inference engine."""

from .classify import AIClassifyNode, AIGenerateNameNode, AISummarizeNode
from .prompt_evolution import AIPromptEvolutionNode
from .prompt_evolution_loop import AIPromptEvolutionLoopNode

__all__ = [
    "AIClassifyNode",
    "AIGenerateNameNode",
    "AIPromptEvolutionLoopNode",
    "AIPromptEvolutionNode",
    "AISummarizeNode",
]
