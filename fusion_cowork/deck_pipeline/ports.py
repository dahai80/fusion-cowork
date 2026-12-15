# issue #800: Protocol ports keep cross-repository dependencies injectable.
from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, Field

from .state import DeckJobState


class ResearchGateResult(BaseModel):
    passed: bool
    citation_count: int = Field(ge=0)
    gap_queries: list[str] = Field(default_factory=list)


class StaticGateResult(BaseModel):
    passed: bool
    static_score: float = Field(ge=0.0, le=1.0)
    blocking_slide_ids: list[str] = Field(default_factory=list)
    error_count: int = Field(default=0, ge=0)
    warning_count: int = Field(default=0, ge=0)


class VisualGateResult(BaseModel):
    passed: bool
    visual_score: float = Field(ge=0.0, le=1.0)
    failed_slide_defects: dict[str, list[str]] = Field(default_factory=dict)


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
        self, job_id: str, prompt: str, gap_queries: list[str] | None = None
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
    async def run_visual_qa(self, job_id: str, renders: list[dict[str, Any]]) -> tuple[dict[str, Any], int]: ...


class HarnessGatePort(Protocol):
    async def eval_research(self, job_id: str, dossier: dict[str, Any]) -> ResearchGateResult: ...
    async def eval_static(self, job_id: str, compile_resp: dict[str, Any]) -> StaticGateResult: ...
    async def eval_visual(
        self, job_id: str, renders: list[dict[str, Any]], vlm_report: dict[str, Any]
    ) -> VisualGateResult: ...


class StateStorePort(Protocol):
    async def save(self, state: DeckJobState) -> None: ...
    async def load(self, job_id: str) -> DeckJobState | None: ...
