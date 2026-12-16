# issue #823: StateStorePort backed by a per-run JSON file under FUSION_COWORK_WEB_DIR.
# The deck pipeline persists DeckJobState at DAG-node boundaries; this adapter
# gives the FSM-level save/load contract without touching the platform RunStateStore
# schema (which is owned by RunRegistry and keyed by run_id with a fixed column set).

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fusion_cowork.deck_pipeline.ports import StateStorePort
from fusion_cowork.deck_pipeline.state import DeckJobState

logger = logging.getLogger(__name__)


def _deck_state_dir() -> Path:
    web_dir = os.environ.get("FUSION_COWORK_WEB_DIR", "")
    base = Path(web_dir) if web_dir else Path.home() / ".fusion-cowork" / "web"
    d = base / "deck_states"
    d.mkdir(parents=True, exist_ok=True)
    return d


class CoworkRunStateStore(StateStorePort):
    def __init__(self, run_id: str):
        self._run_id = run_id
        self._dir = _deck_state_dir()
        logger.info(f"CoworkRunStateStore init run={run_id} dir={self._dir}")

    def _path(self, job_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in job_id)
        return self._dir / f"{self._run_id}_{safe}.json"

    async def save(self, state: DeckJobState) -> None:
        path = self._path(state.job_id)
        data = state.model_dump()
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        logger.info(f"deck_state.save run={self._run_id} job={state.job_id} state={state.state} path={path.name}")

    async def load(self, job_id: str) -> DeckJobState | None:
        path = self._path(job_id)
        if not path.exists():
            logger.info(f"deck_state.load run={self._run_id} job={job_id} miss")
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        state = DeckJobState(**data)
        logger.info(f"deck_state.load run={self._run_id} job={job_id} state={state.state}")
        return state
