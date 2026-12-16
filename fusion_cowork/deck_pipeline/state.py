# issue #800: persisted intelligent-office deck job contract.
from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class JobState(StrEnum):
    INIT_TRIAGE = "INIT_TRIAGE"
    RESEARCHING = "RESEARCHING"
    GATE_RESEARCH = "GATE_RESEARCH"
    PLANNING_AST = "PLANNING_AST"
    COMPILING = "COMPILING"
    GATE_STATIC = "GATE_STATIC"
    PATCHING_STATIC = "PATCHING_STATIC"
    RENDERING_PREVIEW = "RENDERING_PREVIEW"
    VISUAL_REVIEW = "VISUAL_REVIEW"
    PATCHING_VISUAL = "PATCHING_VISUAL"
    DELIVERED = "DELIVERED"
    DELIVERED_DEGRADED = "DELIVERED_DEGRADED"
    FAILED_SAFE = "FAILED_SAFE"


TERMINAL_STATES = frozenset({JobState.DELIVERED, JobState.DELIVERED_DEGRADED, JobState.FAILED_SAFE})


class RevisionMismatchError(Exception):
    def __init__(self, latest_revision: int, slide_manifest: list[dict[str, Any]]):
        super().__init__(f"Revision mismatch, latest={latest_revision}")
        self.latest_revision = latest_revision
        self.slide_manifest = slide_manifest


class RenderPoolUnavailableError(Exception):
    pass


class BestRevision(BaseModel):
    revision: int
    pptx_uri: str
    harness_score: float = Field(ge=0.0, le=1.0)
    remaining_warnings: int = Field(default=0, ge=0)
    diagnostics_snapshot: list[dict[str, Any]] = Field(default_factory=list)
    ast: dict[str, Any] | None = None


class SlidePatchHistory(BaseModel):
    patch_count: int = 0
    seen_hashes: list[str] = Field(default_factory=list)
    last_defect_count: int = 999
    l1_downgraded: bool = False


class RetryCounters(BaseModel):
    research: int = 0
    static_patch: int = 0
    visual_patch: int = 0
    total_patch_calls: int = 0
    infra_transient: int = 0
    revision_conflict: int = 0


class BudgetConfig(BaseModel):
    max_wall_sec: float = 180.0
    max_tokens: int = 120_000
    max_research_retries: int = 2
    max_static_patch_rounds: int = 3
    max_visual_patch_rounds: int = 2
    max_slide_patches: int = 3
    max_total_patch_calls: int = 5
    min_score_gain_per_round: float = 0.05


class DeckJobState(BaseModel):
    job_id: str
    user_prompt: str
    route_mode: Literal["deep_research", "direct_authoring"] = "deep_research"
    state: JobState = JobState.INIT_TRIAGE
    trace_id: str = ""
    gates_human: bool = False
    deck_schema: dict[str, Any] | None = None
    research_dossier: dict[str, Any] | None = None
    research_gap_queries: list[str] = Field(default_factory=list)
    last_citation_count: int = 0
    research_stagnant_rounds: int = 0
    deck_id: str | None = None
    current_revision: int = 0
    current_pptx_uri: str | None = None
    current_ast: dict[str, Any] | None = None
    slide_manifest: list[dict[str, Any]] = Field(default_factory=list)
    last_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    pending_previews: list[dict[str, Any]] = Field(default_factory=list)
    visual_defects: dict[str, list[str]] = Field(default_factory=dict)
    best_revision: BestRevision | None = None
    last_static_score: float = 0.0
    last_composite_score: float = 0.0
    dirty_slide_ids: list[str] = Field(default_factory=list)
    slide_patch_history: dict[str, SlidePatchHistory] = Field(default_factory=dict)
    pending_l1_instructions: dict[str, str] = Field(default_factory=dict)
    retries: RetryCounters = Field(default_factory=RetryCounters)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    used_tokens: int = 0
    degradation_flags: list[str] = Field(default_factory=list)


class DeliveryResult(BaseModel):
    job_id: str
    status: JobState
    pptx_uri: str | None = None
    revision: int | None = None
    harness_score: float | None = None
    degradation_flags: list[str] = Field(default_factory=list)
    residual_warnings: list[dict[str, Any]] = Field(default_factory=list)
    fallback_markdown: str | None = None
