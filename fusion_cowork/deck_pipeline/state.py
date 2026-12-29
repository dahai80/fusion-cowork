# issue #800: canonical models plus cowork-local runtime state.
from __future__ import annotations

from typing import Any

from fusion_contracts import (
    BestRevision as CanonicalBestRevision,
)
from fusion_contracts import (
    BudgetConfig,
    DeliveryResult,
    JobState,
    RetryCounters,
    SlidePatchHistory,
)
from fusion_contracts import (
    DeckJobState as CanonicalDeckJobState,
)

__all__ = [
    "TERMINAL_STATES",
    "BestRevision",
    "BudgetConfig",
    "DeckJobState",
    "DeliveryResult",
    "JobState",
    "RenderPoolUnavailableError",
    "RetryCounters",
    "RevisionMismatchError",
    "SlidePatchHistory",
]


class BestRevision(CanonicalBestRevision):
    ast: dict[str, Any] | None = None
    visual_score: float | None = None


class DeckJobState(CanonicalDeckJobState):
    best_revision: BestRevision | None = None
    trace_id: str = ""
    gates_human: bool = False
    started_monotonic: float = 0.0
    ast_version: str = ""  # issue #831: empty = pre-versioning (v1-era state)
    # issue #872: accumulated active-processing wall seconds across workflow
    # phases (HITL gate waits between nodes excluded); budget checks add this
    # to the current phase's elapsed time instead of counting human wait.
    active_wall_sec: float = 0.0
    # issue #907: authenticated caller identity propagated from the site
    # (session-derived, never browser-supplied). Bound to every office and
    # studio call as X-Tenant-Id / X-Job-Id so downstream audit records chain
    # site job -> cowork run -> office operation.
    tenant_id: str = ""
    owner_id: str = ""
    site_job_id: str = ""
    # issue #935: grounded-source corpus (fetched page excerpts keyed by
    # citation ref) plus the deterministic fact-verification report computed
    # over the planned AST. Both persist for resume and site surfacing.
    source_corpus: list[dict[str, Any]] = []
    verification: dict[str, Any] | None = None


TERMINAL_STATES = frozenset({JobState.DELIVERED, JobState.DELIVERED_DEGRADED, JobState.FAILED_SAFE})


class RevisionMismatchError(Exception):
    def __init__(self, latest_revision: int, slide_manifest: list[dict[str, Any]]):
        super().__init__(f"Revision mismatch, latest={latest_revision}")
        self.latest_revision = latest_revision
        self.slide_manifest = slide_manifest


class RenderPoolUnavailableError(Exception):
    pass


class PatchRejectedError(Exception):
    # issue #986: office-api rejected a static patch round with 422 (invalid
    # patch op / AST schema violation). Retryable within the static patch
    # budget instead of crashing the run node.
    pass
