import asyncio
import sys

import pytest

from fusion_cowork.factory.config import FactoryLineConfig
from fusion_cowork.factory.runner import FactoryLineRunner


def _cfg(command, timeout=120):
    return FactoryLineConfig(
        {
            "schema_version": "1.0.0",
            "repo": "dahai80/fusion-cli",
            "execution": {"step_timeout_sec": timeout},
            "verification": {"commands": [{"name": "check", "cmd": command}]},
        }
    )


def test_verify_uses_harness_bounded_result(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_HARNESS_FACTORY_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("FUSION_HARNESS_FACTORY_MAX_OUTPUT_BYTES", "4096")
    runner = FactoryLineRunner(
        _cfg(f"\"{sys.executable}\" -c \"import os; os.write(1, b'x' * 1048576); os.write(2, b'y' * 1048576)\"")
    )
    checks = asyncio.run(runner._station_verify({"worktree_path": str(tmp_path)}))
    assert len(checks) == 1
    assert checks[0]["passed"] is False
    assert checks[0]["status"] == "failed"
    assert checks[0]["output_limit_exceeded"] is True
    assert checks[0]["gate_execution_id"]
    assert len(checks[0]["output_tail"]) <= 2000
    logs = list((tmp_path / "logs").glob("*.jsonl"))
    assert len(logs) == 1


def test_verify_timeout_preserves_legacy_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_HARNESS_FACTORY_LOG_DIR", str(tmp_path / "logs"))
    runner = FactoryLineRunner(_cfg("sleep 60", timeout=0.1))
    checks = asyncio.run(runner._station_verify({"worktree_path": str(tmp_path)}))
    assert checks[0]["passed"] is False
    assert checks[0]["timed_out"] is True
    assert checks[0]["name"] == "check"
    assert checks[0]["cmd"] == "sleep 60"
    assert "duration_sec" in checks[0]
    assert "output_tail" in checks[0]


def test_verify_success_preserves_stdout_and_stderr_tails(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_HARNESS_FACTORY_LOG_DIR", str(tmp_path / "logs"))
    command = f'"{sys.executable}" -c \'import os; os.write(1, b"build-id\\n"); os.write(2, b"warning-line\\n")\''
    runner = FactoryLineRunner(_cfg(command))
    checks = asyncio.run(runner._station_verify({"worktree_path": str(tmp_path)}))
    assert checks[0]["passed"] is True
    assert checks[0]["output_tail"] == "build-id\nwarning-line\n"


@pytest.mark.parametrize("exit_code", [0, 7])
def test_verify_preserves_true_final_merged_tail(tmp_path, monkeypatch, exit_code):
    monkeypatch.setenv("FUSION_HARNESS_FACTORY_LOG_DIR", str(tmp_path / "logs"))
    command = (
        f'"{sys.executable}" -c \'import os,sys; '
        'os.write(1, b"A" * 5000); os.write(2, b"TERMINAL-ERROR"); '
        f'sys.exit({exit_code})\''
    )
    runner = FactoryLineRunner(_cfg(command))
    checks = asyncio.run(runner._station_verify({"worktree_path": str(tmp_path)}))
    assert checks[0]["passed"] is (exit_code == 0)
    assert checks[0]["output_bytes"] == 5014
    assert len(checks[0]["output_tail"]) == 2000
    assert checks[0]["output_tail"] == ("A" * 5000 + "TERMINAL-ERROR")[-2000:]
    assert checks[0]["output_tail"].endswith("TERMINAL-ERROR")
