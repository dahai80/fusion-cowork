# V2.2.1 execution-gateway Task 12 — browser process guardrails.
# Contract: browser process config no longer grants blanket commercial
# capabilities from requested origins; CDP remote origins are restricted to
# explicit test/own-site configuration; the pre-effect gate fires immediately
# before the actual browser/input effect; stop tracks the process group;
# startup reconciliation detects leftover engines and fails closed.


import pytest

from fusion_cowork.fusion_browser import FusionBrowserError, FusionBrowserManaged, resolve_allowed_origins
from fusion_cowork.managed_browser import ManagedBrowser


class TestOriginGuardrails:
    def test_requested_origin_not_auto_allowed(self, monkeypatch):
        monkeypatch.delenv("FUSION_BROWSER_ALLOWED_ORIGINS", raising=False)
        monkeypatch.delenv("FUSION_BROWSER_TRUST_REQUESTED_ORIGIN", raising=False)
        # requested URL origin is NOT granted implicitly (blanket grant removed)
        assert resolve_allowed_origins("https://freelancer.example.com/post/1") == []

    def test_explicit_test_origin_flag_allows(self, monkeypatch):
        monkeypatch.setenv("FUSION_BROWSER_TRUST_REQUESTED_ORIGIN", "1")
        monkeypatch.delenv("FUSION_BROWSER_ALLOWED_ORIGINS", raising=False)
        assert resolve_allowed_origins("https://own-site.example/x") == ["https://own-site.example"]

    def test_env_origins_still_honored(self, monkeypatch):
        monkeypatch.setenv("FUSION_BROWSER_ALLOWED_ORIGINS", "https://a.example, https://b.example")
        monkeypatch.delenv("FUSION_BROWSER_TRUST_REQUESTED_ORIGIN", raising=False)
        assert resolve_allowed_origins(None) == ["https://a.example", "https://b.example"]


class TestTokenCapabilities:
    def test_engine_config_no_blanket_capabilities(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FUSION_BROWSER_TOKEN_CAPABILITIES", raising=False)
        mgr = FusionBrowserManaged(state_root=tmp_path)
        cfg = mgr._engine_config(run_dir=tmp_path)
        assert cfg["tokenCapabilities"] != ["all"]
        assert isinstance(cfg["tokenCapabilities"], list) and cfg["tokenCapabilities"]

    def test_engine_config_capability_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FUSION_BROWSER_TOKEN_CAPABILITIES", "session.create,observe")
        mgr = FusionBrowserManaged(state_root=tmp_path)
        cfg = mgr._engine_config(run_dir=tmp_path)
        assert cfg["tokenCapabilities"] == ["session.create", "observe"]


class TestPreEffectGate:
    def test_execute_denied_before_engine_call(self, tmp_path):
        from fusion_cowork.server.execution_gate import BindingDenied, ExecutionGate

        gate = ExecutionGate(path=tmp_path / "g.json")
        mgr = FusionBrowserManaged(state_root=tmp_path, gate=gate)
        calls = []

        class _Boom:
            def execute(self, *a, **k):
                calls.append(1)
                raise AssertionError("engine must not be called")

        mgr._client = _Boom()
        binding = {
            "session_id": "sess-1",
            "epoch": 1,
            "lease_id": "lease-x",
            "operation_id": "op-1",
            "step_id": "step-1",
            "expires_at": 1.0,  # expired → denied
        }
        with pytest.raises(BindingDenied):
            mgr.execute("sess-1", "click", target_node_id="n1", binding=binding)
        assert calls == []

    def test_execute_without_binding_denied_when_gate_attached(self, tmp_path):
        from fusion_cowork.server.execution_gate import BindingDenied, ExecutionGate

        gate = ExecutionGate(path=tmp_path / "g.json")
        mgr = FusionBrowserManaged(state_root=tmp_path, gate=gate)
        with pytest.raises(BindingDenied):
            mgr.execute("sess-1", "click")

    def test_execute_allowed_with_valid_binding(self, tmp_path):
        from fusion_cowork.server.execution_gate import ExecutionGate

        gate = ExecutionGate(path=tmp_path / "g.json")
        mgr = FusionBrowserManaged(state_root=tmp_path, gate=gate)

        class _Ok:
            def execute(self, session_id, action, target_node_id=None, payload_text=None):
                class Info:
                    sessionId = session_id
                    url = "https://x/"
                    title = "t"
                    axTreeMarkdown = ""
                    interactiveNodes = []
                    screenshotPng = None
                    evaluateResult = None
                    executionTimeMs = 1

                return Info()

        mgr._client = _Ok()
        binding = {
            "session_id": "sess-1",
            "epoch": 1,
            "lease_id": "lease-x",
            "operation_id": "op-1",
            "step_id": "step-1",
            "expires_at": 4102444800.0,
        }
        gate.bind(binding)
        out = mgr.execute("sess-1", "click", target_node_id="n1", binding=binding)
        assert out["session_id"] == "sess-1"


class TestProcessGroup:
    def test_stop_kills_process_group(self, tmp_path, monkeypatch):
        import signal
        import subprocess

        killed = []
        mgr = FusionBrowserManaged(state_root=tmp_path)
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        mgr.proc = proc
        monkeypatch.setattr(proc, "send_signal", lambda sig: killed.append(sig))
        # first wait (after SIGTERM) times out; the post-SIGKILL wait succeeds
        waits = {"n": 0}

        def _wait(timeout=None):
            waits["n"] += 1
            if waits["n"] == 1:
                raise subprocess.TimeoutExpired("sleep", 1)
            return 0

        monkeypatch.setattr(proc, "wait", _wait)
        monkeypatch.setattr(proc, "kill", lambda: killed.append("SIGKILL"))
        mgr._terminate_proc()
        assert signal.SIGTERM in killed and "SIGKILL" in killed

    def test_reconciliation_detects_leftovers_fails_closed(self, tmp_path):
        import subprocess

        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            run_dir = tmp_path / "abcd1234-x"
            run_dir.mkdir()
            (run_dir / "engine.pid").write_text(str(proc.pid), encoding="utf-8")
            leftovers = FusionBrowserManaged.reconcile_leftovers(tmp_path)
            assert leftovers == [str(run_dir)]
            # fails closed: constructing with reconciliation raises
            with pytest.raises(FusionBrowserError):
                FusionBrowserManaged(state_root=tmp_path, reconcile=True)
        finally:
            proc.kill()
            proc.wait(5)


class TestCDPOrigins:
    def test_no_blanket_remote_allow_origins(self, monkeypatch):
        monkeypatch.delenv("FUSION_BROWSER_CDP_ALLOW_ORIGINS", raising=False)
        mgr = ManagedBrowser()
        args = mgr._build_args(url="about:blank", port=9222, headless=False)
        assert "--remote-allow-origins=*" not in args

    def test_explicit_cdp_origins_only(self, monkeypatch):
        monkeypatch.setenv("FUSION_BROWSER_CDP_ALLOW_ORIGINS", "http://127.0.0.1:11480")
        mgr = ManagedBrowser()
        args = mgr._build_args(url="about:blank", port=9222, headless=True)
        assert "--remote-allow-origins=http://127.0.0.1:11480" in args
        assert "--headless=new" in args
