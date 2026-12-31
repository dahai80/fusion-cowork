# issue #800: Protocol ports keep cross-repository dependencies injectable.
# Gate-result Pydantic models now come from the canonical fusion-contracts package.
from __future__ import annotations

import re
from typing import Any, Protocol

from fusion_contracts import ResearchGateResult, StaticGateResult, VisualGateResult

from .state import DeckJobState

__all__ = [
    "AgentStudioPort",
    "extra_latin_terms_from_topic",
    "HarnessGatePort",
    "OfficeMCPPort",
    "ResearchGateResult",
    "StateStorePort",
    "StaticGateResult",
    "VisualGateResult",
]


class OfficeMCPPort(Protocol):
    async def get_deck_schema(self, job_id: str, theme_id: str = "tech_dark") -> dict[str, Any]: ...
    async def compile_deck(self, job_id: str, ast: dict[str, Any], strict_mode: bool = False) -> dict[str, Any]: ...
    async def render_preview(
        self, job_id: str, deck_id: str, revision: int, slide_ids: list[str], dpi: int = 150
    ) -> dict[str, Any]: ...
    async def patch_slide(
        self,
        job_id: str,
        deck_id: str,
        expected_revision: int,
        operations: list[dict[str, Any]],
        rerender_affected: bool = False,
        preview_dpi: int = 150,
    ) -> dict[str, Any]: ...
    async def get_manifest(self, job_id: str, deck_id: str) -> tuple[int, list[dict[str, Any]]]: ...


class AgentStudioPort(Protocol):
    async def run_researcher(
        self, job_id: str, prompt: str, gap_queries: list[str] | None = None, tenant_id: str = ""
    ) -> tuple[dict[str, Any], int]: ...
    async def plan_ast_chunked(
        self, job_id: str, prompt: str, schema: dict[str, Any], dossier: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]: ...
    async def generate_slide_patches(
        self,
        job_id: str,
        schema: dict[str, Any],
        current_ast: dict[str, Any],
        dirty_slide_ids: list[str],
        diagnostics: list[dict[str, Any]],
        visual_defects: dict[str, list[str]],
        l1_instructions: dict[str, str],
    ) -> tuple[list[dict[str, Any]], int]: ...
    async def run_visual_qa(
        self,
        job_id: str,
        renders: list[dict[str, Any]],
        image_fetcher: Any = None,
    ) -> tuple[dict[str, Any], int]: ...


class HarnessGatePort(Protocol):
    # issue #961: user_prompt + corpus_texts feed the topical relevance leg;
    # both optional so existing adapters stay source-compatible.
    async def eval_research(
        self,
        job_id: str,
        dossier: dict[str, Any],
        user_prompt: str = "",
        corpus_texts: list[str] | None = None,
        extra_latin_terms: set[str] | None = None,
    ) -> ResearchGateResult: ...
    async def eval_static(self, job_id: str, compile_resp: dict[str, Any]) -> StaticGateResult: ...
    async def eval_visual(
        self, job_id: str, renders: list[dict[str, Any]], vlm_report: dict[str, Any]
    ) -> VisualGateResult: ...


class StateStorePort(Protocol):
    async def save(self, state: DeckJobState) -> None: ...
    async def load(self, job_id: str) -> DeckJobState | None: ...


def extra_latin_terms_from_topic(topic_en: str) -> set[str]:
    # issue #973: the researcher derives a clean English topical base for the
    # academic leg. Its Latin words are legitimate topical terms — without
    # them a Chinese prompt can never pass the topical gate against an
    # English corpus (CJK bigrams cannot occur in English text). Lives on
    # the ports layer so the orchestrator stays decoupled from adapters.
    return {w.lower() for w in re.findall(r"[A-Za-z]{3,}", topic_en or "")}
