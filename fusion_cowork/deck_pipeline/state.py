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


TERMINAL_STATES = frozenset({JobState.DELIVERED, JobState.DELIVERED_DEGRADED, JobState.FAILED_SAFE})


class RevisionMismatchError(Exception):
    def __init__(self, latest_revision: int, slide_manifest: list[dict[str, Any]]):
        super().__init__(f"Revision mismatch, latest={latest_revision}")
        self.latest_revision = latest_revision
        self.slide_manifest = slide_manifest


class RenderPoolUnavailableError(Exception):
    pass
