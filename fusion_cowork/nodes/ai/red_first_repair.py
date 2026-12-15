"""Red-first L3 self-repair protocol node (digest res_2026-12-14 item 3).

Accepts a candidate code patch only if a freshly written repro test
fails with exit code EXACTLY 1 before the patch and passes after it.
The repro file is SHA-256-pinned and chmod-locked 0o444 so the candidate
cannot silently rewrite the test; a small anti-cheat diff guard refuses
patches that escape the allowlist, exceed diff-size caps, or touch the
repro file itself. The verifier runs the repro as a subprocess — never
in-process — to keep the candidate from observing the check.

Consumed as a cowork AI-processing node (see #758 pattern)."""

import hashlib
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List

from ...engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus

logger = logging.getLogger(__name__)


class AntiCheatViolation(RuntimeError):
    pass


def hash_file(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def lock_file(path: str) -> None:
    os.chmod(path, 0o444)


def _parse_unified_files(patch: str) -> List[str]:
    files = []
    for line in patch.splitlines():
        if line.startswith("--- a/"):
            files.append(line[len("--- a/") :].strip())
        elif line.startswith("--- ") and not line.startswith("--- a/"):
            files.append(line[4:].strip())
    return files


def _count_diff_lines(patch: str) -> int:
    return sum(1 for line in patch.splitlines() if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))


def _apply_unified(workspace: str, patch: str) -> None:
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=patch,
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    )


def _rollback(workspace: str) -> None:
    subprocess.run(["git", "checkout", "--", "."], cwd=workspace, check=False, capture_output=True)
    subprocess.run(["git", "clean", "-fd"], cwd=workspace, check=False, capture_output=True)


class RedFirstRepairNode(BaseNode):
    name = "red_first_repair"
    category = NodeCategory.AI_PROCESSING

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "repro_path": {"type": "string"},
                "patch_unified": {"type": "string"},
                "allowlist": {"type": "array", "items": {"type": "string"}},
                "max_diff_lines": {"type": "integer", "default": 80},
            },
            "required": ["workspace", "repro_path", "patch_unified", "allowlist"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        workspace = str(inputs["workspace"])
        repro = str(inputs["repro_path"])
        patch = str(inputs["patch_unified"])
        allowlist = set(inputs.get("allowlist", []))
        max_lines = int(inputs.get("max_diff_lines", 80))

        touched = _parse_unified_files(patch)
        if not allowlist.issuperset(touched):
            outside = sorted(set(touched) - allowlist)
            raise AntiCheatViolation(f"patch touches files outside allowlist: {outside!r}")
        if Path(repro).name in touched or "repro_test.py" in touched:
            raise AntiCheatViolation("patch rewrites the repro file — refused")
        if _count_diff_lines(patch) > max_lines:
            raise AntiCheatViolation(f"diff exceeds max_diff_lines={max_lines}")

        repro_sha = hash_file(repro)
        lock_file(repro)

        red = subprocess.run(
            ["python", "-m", "pytest", "-q", repro],
            cwd=workspace,
            capture_output=True,
            text=True,
        )
        if red.returncode != 1:
            logger.warning("red-first: repro not red initially (exit=%d)", red.returncode)
            return NodeResult(
                status=NodeStatus.FAILED,
                data={
                    "accepted": False,
                    "red_exit_code": red.returncode,
                    "green_exit_code": -1,
                    "repro_sha256": repro_sha,
                    "repro_locked": True,
                    "refusal": "repro_not_red_initially",
                },
            )

        try:
            _apply_unified(workspace, patch)
        except subprocess.CalledProcessError as e:
            _rollback(workspace)
            return NodeResult(
                status=NodeStatus.FAILED,
                data={
                    "accepted": False,
                    "red_exit_code": 1,
                    "green_exit_code": -1,
                    "repro_sha256": repro_sha,
                    "repro_locked": True,
                    "refusal": f"patch_apply_failed: {e.stderr[:200]}",
                },
            )

        green = subprocess.run(
            ["python", "-m", "pytest", "-q", repro],
            cwd=workspace,
            capture_output=True,
            text=True,
        )
        accepted = green.returncode == 0 and hash_file(repro) == repro_sha
        if not accepted:
            _rollback(workspace)
        return NodeResult(
            status=NodeStatus.SUCCESS if accepted else NodeStatus.FAILED,
            data={
                "accepted": accepted,
                "red_exit_code": 1,
                "green_exit_code": green.returncode,
                "repro_sha256": repro_sha,
                "repro_locked": True,
                "refusal": "" if accepted else "green_not_zero",
            },
        )
