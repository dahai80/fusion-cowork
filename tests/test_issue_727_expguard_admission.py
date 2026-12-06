"""Issue #727: distillation pool admission gate (ExpGuard) — provenance + fault flags required
before experience reuse. Refused candidates quarantine with their fault flags in the refusal record;
delivered_ok trajectories with full evidence receipts are admitted; quarantined entries are
excluded from replay and auditable."""

import pytest

from fusion_cowork.trajectory.plan_cache import PlanLibrary


def _steps(nodes, outputs=True):
    return [{"node_name": n, "status": "success", "output_data": {"ok": True} if outputs else None} for n in nodes]


def _plan(nodes):
    return {"steps": [{"node": n, "when": "always"} for n in nodes]}


SIG = ("node_a", "node_b")


class TestAdmissionGate:
    def test_delivered_ok_with_evidence_admitted(self):
        lib = PlanLibrary()
        ok, rec = lib.admit(
            SIG,
            _plan(["node_a", "node_b"]),
            steps=_steps(["node_a", "node_b"]),
            run_id="r1",
            terminal_class="delivered_ok",
        )
        assert ok is True
        assert rec.admitted is True
        assert rec.reason == "ok"
        assert lib.lookup(SIG) is not None
        assert lib.provenance(SIG).run_id == "r1"

    def test_silent_fault_refused_and_quarantined(self):
        lib = PlanLibrary()
        ok, rec = lib.admit(
            SIG,
            _plan(["node_a", "node_b"]),
            steps=_steps(["node_a", "node_b"]),
            run_id="r2",
            terminal_class="delivered_ok",
            fault_flags=["injected_fault:node_b_timeout"],
        )
        assert ok is False
        assert "unresolved fault flags" in rec.reason
        assert "injected_fault:node_b_timeout" in rec.reason
        assert rec.fault_flags == ["injected_fault:node_b_timeout"]
        assert lib.lookup(SIG) is None  # excluded from replay
        q = lib.quarantined()
        assert SIG in q
        assert q[SIG]["record"].fault_flags == ["injected_fault:node_b_timeout"]
        assert lib.refusals == 1

    def test_resolved_fault_flag_does_not_block(self):
        lib = PlanLibrary()
        ok, rec = lib.admit(
            SIG,
            _plan(["node_a", "node_b"]),
            steps=_steps(["node_a", "node_b"]),
            run_id="r3",
            terminal_class="delivered_ok",
            fault_flags=[{"fault": "flaky_net", "resolved": True}],
        )
        assert ok is True
        assert rec.admitted is True

    def test_wrong_terminal_class_refused(self):
        lib = PlanLibrary()
        ok, rec = lib.admit(
            SIG,
            _plan(["node_a", "node_b"]),
            steps=_steps(["node_a", "node_b"]),
            run_id="r4",
            terminal_class="termination_failure",
        )
        assert ok is False
        assert "terminal_class=termination_failure" in rec.reason
        assert lib.lookup(SIG) is None

    def test_unbacked_step_refused(self):
        lib = PlanLibrary()
        ok, rec = lib.admit(
            SIG, _plan(["node_a", "node_b"]), steps=_steps(["node_a"]), run_id="r5", terminal_class="delivered_ok"
        )
        assert ok is False
        assert "without recorded output evidence" in rec.reason
        assert "node_b" in rec.reason

    def test_quarantine_does_not_pollute_admitted_pool(self):
        lib = PlanLibrary()
        lib.admit(
            SIG,
            _plan(["node_a", "node_b"]),
            steps=_steps(["node_a", "node_b"]),
            run_id="r6",
            terminal_class="task_failed",
        )
        ok2, _ = lib.admit(
            SIG,
            _plan(["node_a", "node_b"]),
            steps=_steps(["node_a", "node_b"]),
            run_id="r7",
            terminal_class="delivered_ok",
        )
        assert ok2 is True
        assert lib.size() == 1
        assert len(lib.quarantined()) == 1
        assert lib.provenance(SIG).admitted is True


class TestCachedCompileWiring:
    @pytest.mark.asyncio
    async def test_refusal_leaves_pool_empty(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_PLAN_CACHE", "1")
        from fusion_cowork.trajectory.plan_cache import cached_compile, get_plan_library

        lib = get_plan_library()
        lib._plans.clear()
        lib._quarantine.clear()
        calls = []

        async def extract():
            calls.append(1)
            return _plan(["node_a", "node_b"])

        plan, from_cache = await cached_compile(
            _steps(["node_a", "node_b"]),
            SIG,
            extract,
            store_ok=True,
            run_id="r8",
            terminal_class="task_failed",
        )
        assert plan.get("steps")  # plan still returns to the caller
        assert from_cache is False
        assert lib.lookup(SIG) is None  # but the pool refused entry
        assert SIG in lib.quarantined()

    @pytest.mark.asyncio
    async def test_admitted_plan_retrievable(self, monkeypatch):
        monkeypatch.setenv("FUSION_COWORK_PLAN_CACHE", "1")
        from fusion_cowork.trajectory.plan_cache import cached_compile, get_plan_library

        lib = get_plan_library()
        lib._plans.clear()
        lib._quarantine.clear()

        async def extract():
            return _plan(["node_a", "node_b"])

        await cached_compile(
            _steps(["node_a", "node_b"]),
            SIG,
            extract,
            store_ok=True,
            run_id="r9",
            terminal_class="delivered_ok",
        )
        plan, from_cache = await cached_compile(
            _steps(["node_a", "node_b"]),
            SIG,
            extract,
            store_ok=True,
        )
        assert from_cache is True
        assert plan == _plan(["node_a", "node_b"])
