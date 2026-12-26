# V2.2.1 execution-gateway Task 11 — durable cowork correlation registry.
# Contract under test (docs/auto-business-v2.2/execution-capability.md):
# same key/same input replays the original run; same key/different input rejects;
# cancel-before-start and restart+late duplicate start produce zero actual starts;
# start response loss becomes start_unknown and only lookup proceeds; unsupported
# executors stay unsupported (never silent success); cancellation tombstones first,
# then cancels downstream idempotently; late completion never resumes cancelled work.

import json
import threading

import pytest

from fusion_cowork.server.correlation import (
    CancelledBeforeStart,
    CorrelationConflict,
    CorrelationRegistry,
    InvalidRequest,
    LockTimeout,
    StartUnknown,
)


def _req(**over):
    base = {
        "tenant_id": "t1",
        "run_id": "r1",
        "contract_version": 3,
        "milestone_id": "m1",
        "build_version": 7,
        "executor": "cowork",
        "budget_reservation_id": "res-1",
        "input_hash": "in-hash-1",
        "policy_binding_hash": "pol-1",
    }
    base.update(over)
    return base


def _registry(tmp_path, **kw):
    # default helper: executor verified (fail-closed is the production default;
    # unsupported behavior is exercised explicitly in TestUnsupported)
    kw.setdefault("capability_source", lambda executor: True)
    return CorrelationRegistry(path=tmp_path / "correlation.json", **kw)


class TestStartReplay:
    def test_first_start_persists_before_return(self, tmp_path):
        reg = _registry(tmp_path)
        ref = reg.start(_req(), launch=lambda req: "exec-run-1")
        assert ref["executor_run_id"] == "exec-run-1"
        assert ref["state"] == "started"
        data = json.loads((tmp_path / "correlation.json").read_text(encoding="utf-8"))
        rec = data["t1:r1"]
        assert rec["executor_run_id"] == "exec-run-1"
        assert rec["state"] == "started"
        assert rec["tenant_id"] == "t1" and rec["run_id"] == "r1"
        # durable identity fields, not work-item labels
        assert rec["input_hash"] == "in-hash-1"
        assert rec["budget_reservation_id"] == "res-1"
        assert rec["policy_binding_hash"] == "pol-1"

    def test_same_key_same_input_returns_original_run(self, tmp_path):
        reg = _registry(tmp_path)
        first = reg.start(_req(), launch=lambda req: "exec-run-1")
        launches = []

        def _launch(req):
            launches.append(req)
            return "exec-run-OTHER"

        second = reg.start(_req(), launch=_launch)
        assert second["executor_run_id"] == first["executor_run_id"] == "exec-run-1"
        assert launches == []  # duplicate start must not launch downstream again

    def test_same_key_different_input_rejected(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        with pytest.raises(CorrelationConflict):
            reg.start(_req(input_hash="different-input"))

    def test_missing_fields_rejected(self, tmp_path):
        reg = _registry(tmp_path)
        bad = _req()
        del bad["input_hash"]
        with pytest.raises(InvalidRequest):
            reg.start(bad)


class TestZeroActualStarts:
    def test_cancel_before_start_blocks_start(self, tmp_path):
        reg = _registry(tmp_path)
        fact = reg.cancel("t1", "r1")
        assert fact["tombstoned"] is True
        launches = []

        with pytest.raises(CancelledBeforeStart):
            reg.start(_req(), launch=lambda req: launches.append(req) or "x")
        assert launches == []

    def test_restart_late_duplicate_start_zero_starts(self, tmp_path):
        reg = _registry(tmp_path)

        def _crash_launch(req):
            raise OSError("dispatch socket died before response")

        with pytest.raises(StartUnknown):
            reg.start(_req(), launch=_crash_launch)
        fact = reg.lookup("t1", "r1")
        assert fact["state"] == "start_unknown"

        # daemon restarts: a fresh registry over the same durable store
        reg2 = _registry(tmp_path)
        launches = []
        out = reg2.start(_req(), launch=lambda req: launches.append(req) or "x")
        assert out["state"] == "start_unknown"
        assert launches == []  # late duplicate start never re-launches
        # only lookup proceeds, and lookup answers from the durable record
        assert reg2.lookup("t1", "r1")["state"] == "start_unknown"

    def test_start_response_loss_only_lookup_proceeds(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        reg.mark_start_unknown("t1", "r1")
        launches = []
        out = reg.start(_req(), launch=lambda req: launches.append(req) or "x")
        assert out["state"] == "start_unknown"
        assert launches == []


class TestUnsupported:
    def test_unverified_executor_stays_unsupported(self, tmp_path):
        reg = _registry(tmp_path, capability_source=lambda executor: False)
        launches = []
        out = reg.start(_req(), launch=lambda req: launches.append(req) or "x")
        assert out["state"] == "unsupported"
        assert launches == []  # not silent success, not started
        assert reg.lookup("t1", "r1")["state"] == "unsupported"

    def test_verified_executor_starts(self, tmp_path):
        reg = _registry(tmp_path, capability_source=lambda executor: True)
        ref = reg.start(_req(), launch=lambda req: "exec-run-1")
        assert ref["state"] == "started"


class TestCancel:
    def test_tombstone_persisted_before_downstream_cancel(self, tmp_path):
        order = []
        reg = _registry(
            tmp_path,
            cancel_adapter=lambda tenant, run: order.append("downstream") or {"ok": True},
        )
        orig_save = reg._save_locked

        def _spy_save(rec):
            if rec.get("cancel_tombstone"):
                order.append("tombstone-persisted")
            return orig_save(rec)

        reg._save_locked = _spy_save
        reg.start(_req(), launch=lambda req: "exec-run-1")
        order.clear()
        fact = reg.cancel("t1", "r1")
        assert fact["tombstoned"] is True
        assert order.index("tombstone-persisted") < order.index("downstream")

    def test_cancel_unknown_executor_never_assumes_cancelled(self, tmp_path):
        reg = _registry(tmp_path, cancel_adapter=lambda t, r: {"ok": True})
        fact = reg.cancel("t1", "r1")  # no record, no executor_run_id
        assert fact["requested"] is True
        assert fact["acknowledged"] is False  # unknown executor is not "cancelled"
        assert fact["terminal"] is False

    def test_cancel_receipt_recorded_separately(self, tmp_path):
        receipts = []

        def _adapter(tenant, run):
            receipts.append((tenant, run))
            return {"receipt": "rcpt-9", "ok": True}

        reg = _registry(tmp_path, cancel_adapter=_adapter)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        fact = reg.cancel("t1", "r1")
        assert fact["acknowledged"] is True
        assert fact["cancel_receipt"] == "rcpt-9"
        assert receipts == [("t1", "r1")]

    def test_downstream_transport_timeout_not_terminal(self, tmp_path):
        def _adapter(tenant, run):
            raise TimeoutError("downstream cancel timed out")

        reg = _registry(tmp_path, cancel_adapter=_adapter)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        fact = reg.cancel("t1", "r1")
        assert fact["acknowledged"] is False
        assert fact["terminal"] is False  # timeout is not a terminal verdict
        assert fact["tombstoned"] is True  # but the tombstone stands

    def test_cancel_is_idempotent(self, tmp_path):
        calls = []
        reg = _registry(tmp_path, cancel_adapter=lambda t, r: calls.append(1) or {"ok": True})
        reg.start(_req(), launch=lambda req: "exec-run-1")
        reg.cancel("t1", "r1")
        fact = reg.cancel("t1", "r1")
        assert calls.count(1) == 1  # downstream cancel issued once
        assert fact["tombstoned"] is True


class TestLateCompletion:
    def test_late_terminal_does_not_resume_cancelled(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        reg.cancel("t1", "r1")
        fact = reg.mark_terminal("t1", "r1", terminal_state="succeeded", final_cost_minor=500)
        assert fact["state"] == "cancelled"  # stays cancelled, never resumes
        assert fact["cancel_tombstone"] is True
        assert fact["final_cost_minor"] == 500
        assert fact["terminal_state"] == "succeeded"

    def test_terminal_on_live_run(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        fact = reg.mark_terminal("t1", "r1", terminal_state="failed", final_cost_minor=120)
        assert fact["state"] == "terminal"
        assert fact["terminal_state"] == "failed"
        assert fact["final_cost_minor"] == 120


class TestConcurrency:
    def test_reader_snapshots_while_writer_busy(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        started = threading.Event()
        release = threading.Event()

        def _slow_launch(req):
            started.set()
            release.wait(5)
            return "exec-run-2"

        def _writer():
            reg.start(_req(run_id="r2"), launch=_slow_launch)

        t = threading.Thread(target=_writer)
        t.start()
        try:
            assert started.wait(5)
            # independent reader works while the writer holds the per-run lock
            facts = reg.facts()
            assert facts["t1:r1"]["state"] == "started"
        finally:
            release.set()
            t.join(5)
        assert reg.lookup("t1", "r2")["state"] == "started"

    def test_lock_timeout_fails_visibly(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        # hold the cross-process file lock from "another process"
        lock_path = reg.lock_path
        import fcntl

        with open(lock_path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                with pytest.raises(LockTimeout):
                    reg.lookup("t1", "r1", lock_timeout=0.05)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        # no leaked child, lock released, registry still usable
        assert reg.lookup("t1", "r1")["state"] == "started"

    def test_store_survives_reopen(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        reg.mark_terminal("t1", "r1", terminal_state="succeeded", final_cost_minor=42)
        reg2 = _registry(tmp_path)
        fact = reg2.lookup("t1", "r1")
        assert fact["state"] == "terminal"
        assert fact["final_cost_minor"] == 42
        assert fact["executor_run_id"] == "exec-run-1"

    def test_reconcile_lists_existing_ids(self, tmp_path):
        reg = _registry(tmp_path)
        reg.start(_req(), launch=lambda req: "exec-run-1")
        reg.start(_req(run_id="r2"), launch=lambda req: "exec-run-2")
        reg2 = _registry(tmp_path)
        existing = reg2.reconcile()
        ids = {e["run_id"] for e in existing}
        assert ids == {"r1", "r2"}
