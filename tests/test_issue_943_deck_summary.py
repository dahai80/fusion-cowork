import logging

from fusion_cowork.deck_pipeline.state import DeckJobState
from fusion_cowork.engine.run_persistence import RunStateStore

logger = logging.getLogger(__name__)


def test_terminal_deck_summary_keeps_delivery_projection_without_ast(tmp_path):
    store = RunStateStore(tmp_path / "run.db")
    deck_state = DeckJobState(
        job_id="deck-943",
        user_prompt="Research inference engines",
        state="DELIVERED",
        deck_id="dk_943",
        current_revision=3,
        research_dossier={"sources": [{"content": "x" * 20000}]},
        source_corpus=[{"content": "y" * 20000}],
    )
    store.save_summary(
        {
            "run_id": "run_943",
            "workflow_id": "office_research_deck",
            "status": "success",
            "steps": [
                {
                    "node_id": "triage",
                    "status": "success",
                    "output_data": {"deck_state": deck_state.model_dump(mode="json")},
                },
                {
                    "node_id": "deliver",
                    "status": "success",
                    "output_data": {
                        "deck_state": deck_state.model_dump(mode="json"),
                        "job_id": "deck-943",
                        "deck_id": "dk_943",
                        "revision": 3,
                        "delivered": True,
                    },
                },
            ],
        }
    )
    record = store.load_summary("run_943")
    store.close()
    deliver = record["steps"][-1]["output_data"]
    assert deliver["deck_id"] == "dk_943"
    assert deliver["revision"] == 3
    assert deliver["delivered"] is True
    assert deliver["deck_state"]["state"] == "DELIVERED"
    assert deliver["deck_state"]["deck_id"] == "dk_943"
    assert deliver["deck_state"]["current_revision"] == 3
    assert "research_dossier" not in deliver["deck_state"]
    assert "source_corpus" not in deliver["deck_state"]
    assert record["steps"][-1]["output_truncated"] is True
    logger.info("terminal deck delivery projection survived summary persistence")


def test_terminal_deck_projection_remains_loadable_for_recovery(tmp_path):
    store = RunStateStore(tmp_path / "run.db")
    deck_state = DeckJobState(
        job_id="deck-recovery",
        user_prompt="Research inference engines",
        state="DELIVERED_DEGRADED",
        deck_id="dk_recovery",
        current_revision=2,
        research_dossier={"sources": [{"content": "x" * 20000}]},
    )
    store.save_summary(
        {
            "run_id": "run_recovery",
            "workflow_id": "office_research_deck",
            "status": "failed",
            "steps": [
                {
                    "node_id": "deliver",
                    "status": "failed",
                    "output_data": {"deck_state": deck_state.model_dump(mode="json")},
                }
            ],
        }
    )
    record = store.load_summary("run_recovery")
    store.close()
    projected = record["steps"][0]["output_data"]["deck_state"]
    restored = DeckJobState(**projected)
    assert restored.state.value == "DELIVERED_DEGRADED"
    assert restored.deck_id == "dk_recovery"
