"""Red-first L3 self-repair protocol node — digest res_2026-12-14 item 3.

A candidate code patch is accepted only if a freshly written repro test
goes from red (exit code exactly 1) before the patch to green (exit code
0) after it. The repro file is SHA-256-pinned and chmod-locked 0o444 so
the candidate cannot quietly rewrite the test; a small anti-cheat diff
guard refuses patches that widen scope beyond an allowlist or past
diff-size caps. The verifier runs as a subprocess — never import-time,
never in-process — to keep the candidate from observing the check."""

import asyncio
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
    assert "return x" in Path(target).read_text()
