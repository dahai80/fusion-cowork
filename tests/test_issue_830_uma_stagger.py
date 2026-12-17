# issue #830: UMA stagger semaphore between the soffice render pool and the
# VLM before VISUAL_REVIEW. Offline: probes and free-memory reads are
# monkeypatched; the opt-in flag FUSION_COWORK_UMA_STAGGER keeps the FSM
# unchanged when unset.
from __future__ import annotations

import sys

import pytest

from fusion_cowork.deck_pipeline import DeckJobState, DeckOrchestrator, JobState, uma
from tests.test_issue_800_deck_pipeline import FakeHarness, FakeOffice, FakeStore, FakeStudio


@pytest.fixture(autouse=True)
def _stagger_on(monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_UMA_STAGGER", "1")


def test_disabled_when_env_absent(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_UMA_STAGGER", raising=False)
    assert uma.enabled() is False


def test_enabled_flag_variants(monkeypatch):
    for val in ("1", "true", "YES", "on"):
        monkeypatch.setenv("FUSION_COWORK_UMA_STAGGER", val)
        assert uma.enabled() is True, val
    for val in ("0", "false", "OFF", "no", ""):
        monkeypatch.setenv("FUSION_COWORK_UMA_STAGGER", val)
        assert uma.enabled() is False, val


def test_soffice_exit_wait_returns_when_exits(monkeypatch):
    seq = iter([True, True, False])
    monkeypatch.setattr(uma, "soffice_running", lambda: next(seq))
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 8 * 1024**3)
    import asyncio

    assert asyncio.run(uma.wait_soffice_exit(timeout=5, poll=0.01)) is True


def test_soffice_exit_wait_times_out(monkeypatch):
    monkeypatch.setattr(uma, "soffice_running", lambda: True)
    import asyncio

    assert asyncio.run(uma.wait_soffice_exit(timeout=0.2, poll=0.01)) is False


def test_memory_floor_miss_blocks_window(monkeypatch):
    monkeypatch.setattr(uma, "soffice_running", lambda: False)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 1 * 1024**3)
    import asyncio

    assert asyncio.run(uma.vlm_window_ready(timeout=1, poll=0.01)) is False


def test_memory_floor_env_override(monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_VLM_MIN_FREE_BYTES", "1000")
    monkeypatch.setattr(uma, "soffice_running", lambda: False)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 2000)
    import asyncio

    assert asyncio.run(uma.vlm_window_ready(timeout=1, poll=0.01)) is True


def test_invalid_floor_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_VLM_MIN_FREE_BYTES", "not-a-number")
    assert uma.min_free_bytes() == uma.DEFAULT_VLM_MIN_FREE_BYTES


def test_missing_psutil_probe_is_unconstrained(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert uma.host_free_bytes() >= (1 << 61)


def test_memory_lease_acquire_release_telemetry(monkeypatch):
    monkeypatch.setattr(uma, "soffice_running", lambda: False)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 9 * 1024**3)
    import asyncio

    async def run():
        async with uma.MemoryLease(job_id="j1") as lease:
            assert lease.acquired is True
            return lease.telemetry()

    tel = asyncio.run(run())
    assert tel["event"] == "uma_cycle"
    assert tel["job_id"] == "j1"
    assert tel["acquired"] is True


def test_memory_lease_raises_on_pressure(monkeypatch):
    monkeypatch.setattr(uma, "soffice_running", lambda: False)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 0)
    import asyncio

    async def run():
        async with uma.MemoryLease(job_id="j2"):
            pass

    with pytest.raises(uma.MemoryPressureError):
        asyncio.run(run())


def _pipeline():
    office, studio, harness, store = FakeOffice(), FakeStudio(), FakeHarness(), FakeStore()
    orchestrator = DeckOrchestrator(office, studio, harness, store)
    state = DeckJobState(job_id="job-830", user_prompt="Build a research deck")
    return state, orchestrator, office, studio, harness, store


def test_stagger_bypasses_vlm_on_memory_pressure(monkeypatch):
    monkeypatch.setattr(uma, "soffice_running", lambda: False)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 0)
    state, orchestrator, office, studio, harness, store = _pipeline()
    result = asyncio_run(orchestrator.run(state))
    assert result.status == JobState.DELIVERED_DEGRADED
    assert "L2_VLM_UNAVAILABLE_BYPASSED" in result.degradation_flags
    assert not any(call[0] == "run_visual_qa" for call in studio.calls)
    assert result.pptx_uri == "pptx://rev-1"


def test_stagger_passes_through_when_window_ready(monkeypatch):
    monkeypatch.setattr(uma, "soffice_running", lambda: False)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 36 * 1024**3)
    state, orchestrator, office, studio, harness, store = _pipeline()
    result = asyncio_run(orchestrator.run(state))
    assert result.status == JobState.DELIVERED
    assert any(call[0] == "run_visual_qa" for call in studio.calls)


def test_stagger_off_uses_existing_behavior(monkeypatch):
    monkeypatch.delenv("FUSION_COWORK_UMA_STAGGER", raising=False)
    monkeypatch.setattr(uma, "soffice_running", lambda: True)
    monkeypatch.setattr(uma, "host_free_bytes", lambda: 0)
    state, orchestrator, office, studio, harness, store = _pipeline()
    result = asyncio_run(orchestrator.run(state))
    assert result.status == JobState.DELIVERED
    assert any(call[0] == "run_visual_qa" for call in studio.calls)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
