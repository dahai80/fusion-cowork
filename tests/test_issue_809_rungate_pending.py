# issue #809 (cowork slice): bounded RunGate admission — global/per-key pending caps,
# monotonic queue deadlines, cancellation cleanup with no waiter/reservation leaks,
# 429 + Retry-After on admission rejection, and bounded run-record retention.

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from fusion_cowork.engine.run_gate import RunAdmissionRejected, RunGate

STATIC_KEY = "test-key-809"
HEADERS = {"Authorization": f"Bearer {STATIC_KEY}"}


def test_admit_pending_global_cap_reason_bounded():
    gate = RunGate(max_running=1, max_per_key=1, max_pending=1)
    assert gate.admit_pending("k1")["admitted"] is True
    second = gate.admit_pending("k2")
    assert second["admitted"] is False
    assert second["reason"] == "global_pending_saturated"


def test_admit_pending_per_key_cap_reason_bounded():
    gate = RunGate(max_running=1, max_per_key=1, max_pending_per_key=1)
    assert gate.admit_pending("k1")["admitted"] is True
    second = gate.admit_pending("k1")
    assert second["admitted"] is False
    assert second["reason"] == "key_pending_saturated"
    # distinct key still has room
    assert gate.admit_pending("k2")["admitted"] is True


def test_promote_and_cancel_pending_clean_up_no_leak():
    gate = RunGate(max_running=2, max_per_key=2, max_pending=2)
    t1 = gate.admit_pending("k1")["ticket"]
    t2 = gate.admit_pending("k1")["ticket"]
    assert gate.status()["pending_by_key"] == {"k1": 2}
    gate.promote_pending(t1)
    assert gate.status()["pending_by_key"] == {"k1": 1}
    gate.cancel_pending(t2)
    assert gate.status()["pending_by_key"] == {}
    # double-cancel is a no-op (no leak, no raise)
    gate.cancel_pending(t2)


@pytest.mark.asyncio
async def test_acquire_reserved_expired_ticket_raises_and_cleans():
    gate = RunGate(max_running=1, max_per_key=1, pending_ttl=0.05)
    gate.try_reserve("k1")  # saturate the running slot
    adm = gate.admit_pending("k1")
    assert adm["admitted"] is True
    with pytest.raises(TimeoutError):
        await gate.acquire_reserved("k1", ticket=adm["ticket"])
    assert gate.status()["pending_by_key"] == {}
    # ticket is gone: promote/cancel after expiry are no-ops
    gate.promote_pending(adm["ticket"])


@pytest.mark.asyncio
async def test_acquire_reserved_promotes_ticket_on_slot_acquire():
    gate = RunGate(max_running=1, max_per_key=1, max_pending=5)
    gate.try_reserve("k1")
    adm = gate.admit_pending("k1")
    assert gate.status()["pending_by_key"] == {"k1": 1}

    async def release_soon():
        await asyncio.sleep(0.05)
        gate.release("k1")

    releaser = asyncio.create_task(release_soon())
    await gate.acquire_reserved("k1", ticket=adm["ticket"])
    await releaser
    assert gate.status()["pending_by_key"] == {}
    assert gate.status()["running_by_key"] == {"k1": 1}


def test_admit_pending_disabled_gate_rejects_with_reason():
    gate = RunGate()
    adm = gate.admit_pending("k1")
    assert adm["admitted"] is False
    assert adm["reason"] == "gate_disabled"


def test_status_exposes_pending_caps():
    gate = RunGate(max_running=2, max_per_key=1, max_pending=3, max_pending_per_key=2)
    s = gate.status()
    assert s["max_pending"] == 3
    assert s["max_pending_per_key"] == 2


def test_from_env_parses_pending_envs(monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_MAX_RUNNING_RUNS", "4")
    monkeypatch.setenv("FUSION_COWORK_MAX_PENDING_RUNS", "8")
    monkeypatch.setenv("FUSION_COWORK_MAX_PENDING_PER_KEY", "2")
    monkeypatch.setenv("FUSION_COWORK_PENDING_TTL_SECONDS", "12.5")
    gate = RunGate.from_env()
    assert gate.status() == {
        "enabled": True,
        "max_running": 4,
        "max_per_key": 0,
        "max_pending": 8,
        "max_pending_per_key": 2,
        "pending_ttl": 12.5,
        "cap_source": "static",
        "running_by_key": {},
        "pending_by_key": {},
    }


def test_admission_rejected_exception_carries_reason():
    err = RunAdmissionRejected("global_pending_saturated")
    assert err.reason == "global_pending_saturated"
    assert int(err.retry_after) > 0


@pytest.fixture
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", STATIC_KEY)
    monkeypatch.setenv("FUSION_COWORK_MAX_RUNNING_PER_KEY", "1")
    monkeypatch.setenv("FUSION_COWORK_MAX_PENDING_PER_KEY", "1")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    monkeypatch.setattr(web_api.RunRegistry, "_execute", AsyncMock(return_value=None))
    app = web_api.create_web_app(
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app)


def _run_body(key: str):
    return {
        "workflow": {"name": "w", "nodes": {}, "edges": []},
        "concurrency_key": key,
    }


def test_runs_start_429_when_pending_saturated(client):
    r1 = client.post("/api/runs", headers=HEADERS, json=_run_body("k"))
    assert r1.status_code == 202, r1.text
    assert r1.json()["status"] == "running"
    r2 = client.post("/api/runs", headers=HEADERS, json=_run_body("k"))
    assert r2.status_code == 202, r2.text
    assert r2.json()["status"] == "queued"
    r3 = client.post("/api/runs", headers=HEADERS, json=_run_body("k"))
    assert r3.status_code == 429, r3.text
    assert r3.headers.get("retry-after")
    assert r3.json()["detail"]["code"] == "admission_rejected"


def test_runs_start_distinct_key_unaffected(client):
    r1 = client.post("/api/runs", headers=HEADERS, json=_run_body("k"))
    assert r1.status_code == 202
    r2 = client.post("/api/runs", headers=HEADERS, json=_run_body("other"))
    assert r2.status_code == 202
    assert r2.json()["status"] == "running"


def test_run_record_cap_prunes_oldest_terminal(client):
    registry = client.app.state.run_registry
    registry._record_cap = 2
    for i, rid in enumerate(["run_a", "run_b", "run_c"]):
        registry._runs[rid] = {
            "run_id": rid,
            "status": "completed",
            "finished_at": 100.0 + i,
            "steps": [],
        }
    registry._prune_terminal_records()
    assert set(registry._runs.keys()) == {"run_b", "run_c"}


def test_run_record_cap_zero_disables_pruning(client):
    registry = client.app.state.run_registry
    registry._record_cap = 0
    for rid in ["run_a", "run_b", "run_c"]:
        registry._runs[rid] = {"run_id": rid, "status": "completed", "finished_at": 1.0, "steps": []}
    registry._prune_terminal_records()
    assert len(registry._runs) == 3
