"""Red-first L3 self-repair protocol node — digest res_2026-12-14 item 3.

A candidate code patch is accepted only if a freshly written repro test
goes from red (exit code exactly 1) before the patch to green (exit code
0) after it. The repro file is SHA-256-pinned and chmod-locked 0o444 so
the candidate cannot quietly rewrite the test; a small anti-cheat diff
guard refuses patches that widen scope beyond an allowlist or past
diff-size caps. The verifier runs as a subprocess — never import-time,
never in-process — to keep the candidate from observing the check."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from fusion_cowork.nodes.ai.red_first_repair import (
    AntiCheatViolation,
    RedFirstRepairNode,
    hash_file,
    lock_file,
)


@pytest.fixture
def workspace(tmp_path):
    return str(tmp_path)


REPRO_SRC = "import sys\ndef test_repro():\n    from target import fix_me\n    assert fix_me(2) == 4\n"


@pytest.fixture
def repro(workspace):
    p = Path(workspace) / "repro_test.py"
    p.write_text(REPRO_SRC)
    return str(p)


@pytest.fixture
def target(workspace):
    p = Path(workspace) / "target.py"
    p.write_text("def fix_me(x):\n    return x\n")
    return str(p)


def test_hash_and_lock(workspace):
    p = Path(workspace) / "x.txt"
    p.write_text("hello")
    h = hash_file(str(p))
    assert len(h) == 64
    lock_file(str(p))
    assert (p.stat().st_mode & 0o777) == 0o444


def test_red_first_protocol_pass(workspace, repro, target):
    node = RedFirstRepairNode()
    patch = "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x * 2\n"
    out = asyncio.run(
        node.execute(
            {
                "workspace": workspace,
                "repro_path": repro,
                "patch_unified": patch,
                "allowlist": ["target.py"],
            }
        )
    )
    assert out.data["accepted"] is True
    assert out.data["red_exit_code"] == 1
    assert out.data["green_exit_code"] == 0
    assert out.data["repro_locked"] is True
    assert out.data["repro_sha256"] == hash_file(repro)


def test_red_first_node_is_registered():
    from fusion_cowork.engine.node import NodeRegistry
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    assert NodeRegistry.create("red_first_repair") is not None


def test_deleted_repro_after_green_rolls_back_candidate(workspace, target, monkeypatch):
    node = RedFirstRepairNode()
    repro = Path(workspace) / "repro_test.py"
    repro.write_text(REPRO_SRC)
    patch = "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x * 2\n"
    calls = 0

    def run_and_delete(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            repro.unlink()
        return subprocess.CompletedProcess(args[0], 1 if calls == 1 else 0)

    monkeypatch.setattr("fusion_cowork.nodes.ai.red_first_repair._run_pytest", run_and_delete)
    out = asyncio.run(
        node.execute(
            {
                "workspace": workspace,
                "repro_path": str(repro),
                "patch_unified": patch,
                "allowlist": ["target.py"],
            }
        )
    )
    assert out.status.value == "failed"
    assert out.data["accepted"] is False
    assert Path(target).read_text() == "def fix_me(x):\n    return x\n"
    assert repro.read_text() == REPRO_SRC


def test_red_first_protocol_refuses_green_first(workspace, target):
    node = RedFirstRepairNode()
    p = Path(workspace) / "repro_test.py"
    p.write_text("def test_repro():\n    assert True\n")
    out = asyncio.run(
        node.execute(
            {
                "workspace": workspace,
                "repro_path": str(p),
                "patch_unified": "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x * 2\n",
                "allowlist": ["target.py"],
            }
        )
    )
    assert out.data["accepted"] is False
    assert out.data["refusal"] == "repro_not_red_initially"
    assert out.data["red_exit_code"] == 0


def test_anti_cheat_refuses_outside_allowlist(workspace, repro, target):
    node = RedFirstRepairNode()
    patch = (
        "--- a/target.py\n"
        "+++ b/target.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def fix_me(x):\n"
        "-    return x\n"
        "+    return x * 2\n"
        "--- a/secret.txt\n"
        "+++ b/secret.txt\n"
        "@@ -0,0 +1,1 @@\n"
        "+leak\n"
    )
    with pytest.raises(AntiCheatViolation):
        asyncio.run(
            node.execute(
                {
                    "workspace": workspace,
                    "repro_path": repro,
                    "patch_unified": patch,
                    "allowlist": ["target.py"],
                }
            )
        )


def test_anti_cheat_refuses_oversized_diff(workspace, repro, target):
    node = RedFirstRepairNode()
    body = "\n".join(f"+x = {i}" for i in range(50))
    patch = "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,50 @@\n" + body + "\n"
    with pytest.raises(AntiCheatViolation):
        asyncio.run(
            node.execute(
                {
                    "workspace": workspace,
                    "repro_path": repro,
                    "patch_unified": patch,
                    "allowlist": ["target.py"],
                    "max_diff_lines": 20,
                }
            )
        )


def test_anti_cheat_refuses_test_rewrite(workspace, repro, target):
    node = RedFirstRepairNode()
    patch = (
        "--- a/repro_test.py\n"
        "+++ b/repro_test.py\n"
        "@@ -1,4 +1,4 @@\n"
        " import sys\n"
        " def test_repro():\n"
        "     from target import fix_me\n"
        "-    assert fix_me(2) == 4\n"
        "+    assert True\n"
    )
    with pytest.raises(AntiCheatViolation):
        asyncio.run(
            node.execute(
                {
                    "workspace": workspace,
                    "repro_path": repro,
                    "patch_unified": patch,
                    "allowlist": ["target.py"],
                }
            )
        )


def test_rollback_on_green_failure(workspace, repro, target):
    node = RedFirstRepairNode()
    patch = "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x + 1\n"
    out = asyncio.run(
        node.execute(
            {
                "workspace": workspace,
                "repro_path": repro,
                "patch_unified": patch,
                "allowlist": ["target.py"],
            }
        )
    )
    assert out.data["accepted"] is False
    assert out.data["red_exit_code"] == 1
    assert out.data["green_exit_code"] != 0
    assert Path(target).read_text() == "def fix_me(x):\n    return x\n"


def test_rollback_preserves_unrelated_untracked_files(workspace, repro, target):
    unrelated = Path(workspace) / "untracked.txt"
    unrelated.write_text("keep me")
    original_target = Path(target).read_bytes()
    patch = "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x + 1\n"
    out = asyncio.run(
        RedFirstRepairNode().execute(
            {
                "workspace": workspace,
                "repro_path": repro,
                "patch_unified": patch,
                "allowlist": ["target.py"],
            }
        )
    )
    assert out.data["accepted"] is False
    assert unrelated.read_text() == "keep me"
    assert Path(target).read_bytes() == original_target


def test_anti_cheat_checks_destination_paths(workspace, repro, target):
    patch = "--- a/target.py\n+++ b/secret.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x * 2\n"
    with pytest.raises(AntiCheatViolation, match="outside allowlist"):
        asyncio.run(
            RedFirstRepairNode().execute(
                {
                    "workspace": workspace,
                    "repro_path": repro,
                    "patch_unified": patch,
                    "allowlist": ["target.py"],
                }
            )
        )


def test_anti_cheat_rejects_path_traversal(workspace, repro, target):
    patch = "--- a/../escape.py\n+++ b/../escape.py\n@@ -0,0 +1,1 @@\n+leak\n"
    with pytest.raises(AntiCheatViolation, match="unsafe patch path"):
        asyncio.run(
            RedFirstRepairNode().execute(
                {
                    "workspace": workspace,
                    "repro_path": repro,
                    "patch_unified": patch,
                    "allowlist": ["../escape.py"],
                }
            )
        )


def test_repro_must_stay_inside_workspace(workspace, target):
    outside = Path(workspace).parent / "outside-repro"
    outside.mkdir()
    repro = outside / "repro_test.py"
    repro.write_text("def test_repro():\n    assert False\n")
    with pytest.raises(AntiCheatViolation, match="inside workspace"):
        asyncio.run(
            RedFirstRepairNode().execute(
                {
                    "workspace": workspace,
                    "repro_path": str(repro),
                    "patch_unified": "--- a/target.py\n+++ b/target.py\n@@ -1 +1 @@\n-x\n+y\n",
                    "allowlist": ["target.py"],
                }
            )
        )


def test_green_timeout_restores_patch_and_preserves_untracked(workspace, repro, target, monkeypatch):
    unrelated = Path(workspace) / "untracked.txt"
    unrelated.write_text("keep me")
    original_target = Path(target).read_bytes()
    real_run = subprocess.run
    calls = 0

    def fake_run(command, **kwargs):
        nonlocal calls
        if command[:3] == ["git", "apply", "--whitespace=nowarn"]:
            return real_run(command, **kwargs)
        calls += 1
        if calls == 1:
            return subprocess.CompletedProcess(command, 1, "", "")
        raise subprocess.TimeoutExpired(command, 60)

    monkeypatch.setattr(subprocess, "run", fake_run)
    patch = "--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,2 @@\n def fix_me(x):\n-    return x\n+    return x * 2\n"
    out = asyncio.run(
        RedFirstRepairNode().execute(
            {
                "workspace": workspace,
                "repro_path": repro,
                "patch_unified": patch,
                "allowlist": ["target.py"],
            }
        )
    )
    assert out.data["accepted"] is False
    assert out.data["refusal"] == "green_test_timeout"
    assert Path(target).read_bytes() == original_target
    assert unrelated.read_text() == "keep me"


def test_new_file_patch_does_not_require_dev_null_allowlist(workspace, repro, target):
    patch = (
        "--- /dev/null\n"
        "+++ b/helper.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def fix_me(x):\n"
        "+    return x * 2\n"
        "--- a/target.py\n"
        "+++ b/target.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def fix_me(x):\n"
        "-    return x\n"
        "+    from helper import fix_me as twice\n"
        "+    return twice(x)\n"
    )
    out = asyncio.run(
        RedFirstRepairNode().execute(
            {
                "workspace": workspace,
                "repro_path": repro,
                "patch_unified": patch,
                "allowlist": ["target.py", "helper.py"],
            }
        )
    )
    assert out.data["accepted"] is True


def test_patch_rejects_symlink_escape(workspace, repro, target):
    outside = Path(workspace).parent / "outside-target"
    outside.mkdir(exist_ok=True)
    (Path(workspace) / "linked").symlink_to(outside, target_is_directory=True)
    patch = "--- a/linked/escape.py\n+++ b/linked/escape.py\n@@ -0,0 +1,1 @@\n+leak\n"
    with pytest.raises(AntiCheatViolation, match="traverses a symlink"):
        asyncio.run(
            RedFirstRepairNode().execute(
                {
                    "workspace": workspace,
                    "repro_path": repro,
                    "patch_unified": patch,
                    "allowlist": ["linked/escape.py"],
                }
            )
        )
