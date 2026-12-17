# issue #831: AST schema migration hook for in-flight deck jobs.
# DeckAST evolves (v1 -> v2 ...); an in-flight job must migrate mid-flight
# instead of dropping completed work. Migrations are registered as directed
# edges (from_version -> to_version); migrate_state walks the chain from the
# state's current version to CURRENT_AST_VERSION. Real field mappings are
# registered by the deck authoring layer; the registry here is the only
# sanctioned call site (orchestrator, before every FSM phase).

from __future__ import annotations

import logging
from typing import Any, Callable

from fusion_cowork.deck_pipeline.state import DeckJobState

logger = logging.getLogger(__name__)

CURRENT_AST_VERSION = "2"

_MIGRATIONS: dict[tuple[str, str], Callable[[DeckJobState], None]] = {}


def register_migration(from_version: str, to_version: str, fn: Callable[[DeckJobState], None]) -> None:
    _MIGRATIONS[(str(from_version), str(to_version))] = fn
    logger.info(f"ast migration registered: {from_version} -> {to_version}")


def migrate_state(state: DeckJobState) -> DeckJobState:
    version = str(getattr(state, "ast_version", "") or "")
    if not version:
        return state
    guard = 0
    while True:
        nxt = _next_version(version)
        step = _MIGRATIONS.get((version, nxt))
        if step is None:
            break
        step(state)
        version = str(state.ast_version)
        guard += 1
        if guard > 16:
            logger.error(f"ast migration cycle detected: job={state.job_id} edges={sorted(_MIGRATIONS)}")
            return state
    logger.info(f"ast migration settled: job={state.job_id} version={version}")
    return state


def _next_version(version: str) -> str:
    edges = sorted({to for frm, to in _MIGRATIONS if frm == version})
    return edges[0] if edges else version


def registered_migrations() -> dict[tuple[str, str], Callable[[Any], None]]:
    return dict(_MIGRATIONS)
