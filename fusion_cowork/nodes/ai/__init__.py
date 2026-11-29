"""Fusion-Cowork AI nodes — call the fusion-mlx local inference engine."""

from .classify import AIClassifyNode, AIGenerateNameNode, AISummarizeNode
from .prompt_evolution import AIPromptEvolutionNode

__all__ = ["AIClassifyNode", "AIGenerateNameNode", "AISummarizeNode", "AIPromptEvolutionNode"]
