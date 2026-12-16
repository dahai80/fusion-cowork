# issue #800: persisted intelligent-office deck job contract.
# Canonical Pydantic models now live in the fusion-contracts package; this module
# re-exports them and keeps the cowork-local exceptions and TERMINAL_STATES set.
from __future__ import annotations

from typing import Any

from fusion_contracts import (
    BestRevision,
    BudgetConfig,
    DeckJobState,
    DeliveryResult,
    JobState,
    RetryCounters,
    SlidePatchHistory,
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


TERMINAL_STATES = frozenset({JobState.DELIVERED, JobState.DELIVERED_DEGRADED, JobState.FAILED_SAFE})


class RevisionMismatchError(Exception):
    def __init__(self, latest_revision: int, slide_manifest: list[dict[str, Any]]):
        super().__init__(f"Revision mismatch, latest={latest_revision}")
        self.latest_revision = latest_revision
        self.slide_manifest = slide_manifest


class RenderPoolUnavailableError(Exception):
    pass
