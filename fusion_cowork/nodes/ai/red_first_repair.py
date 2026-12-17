"""Red-first L3 self-repair protocol node (digest res_2026-12-14 item 3).

Accepts a candidate code patch only if a freshly written repro test
fails with exit code EXACTLY 1 before the patch and passes after it.
The repro file is SHA-256-pinned and chmod-locked 0o444 so the candidate
cannot silently rewrite the test; a small anti-cheat diff guard refuses
patches that escape the allowlist, exceed diff-size caps, or touch the
repro file itself. The verifier runs the repro as a subprocess — never
in-process — to keep the candidate from observing the check.

Consumed as a cowork AI-processing node (see #758 pattern)."""

import asyncio
import hashlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

from ...engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus, register_node

logger = logging.getLogger(__name__)


class AntiCheatViolation(RuntimeError):
    pass


def hash_file(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def lock_file(path: str) -> None:
    os.chmod(path, 0o444)


def _safe_patch_path(raw: str) -> str:
    value = raw.strip()
    if value == "/dev/null":
        return value
    if value.startswith(("a/", "b/")):
        value = value[2:]
    path = Path(value)
    if path.is_absolute() or not value or ".." in path.parts:
        raise AntiCheatViolation(f"unsafe patch path: {raw!r}")
    return path.as_posix()


def _parse_unified_files(patch: str) -> List[str]:
    files = []
    for line in patch.splitlines():
        if line.startswith(("--- ", "+++ ")):
            files.append(_safe_patch_path(line[4:].split("\t", 1)[0]))
    return sorted({path for path in files if path != "/dev/null"})


def _count_diff_lines(patch: str) -> int:
    return sum(1 for line in patch.splitlines() if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))


def _apply_unified(workspace: str, patch: str, timeout_s: float) -> None:
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=patch,
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


def _snapshot_files(workspace: Path, touched: List[str]) -> Dict[str, Any]:
    snapshots: Dict[str, Any] = {}
    for relative in touched:
        if relative == "/dev/null":
            continue
        path = workspace / relative
        snapshots[relative] = (path.read_bytes(), path.stat().st_mode) if path.exists() else None
    return snapshots


def _restore_snapshots(workspace: Path, snapshots: Dict[str, Any]) -> None:
    # Never use git clean here: unrelated untracked user files are not patch
    # state and must survive a rejected candidate.
    for relative, snapshot in snapshots.items():
        path = workspace / relative
        if snapshot is None:
            path.unlink(missing_ok=True)
            continue
        content, mode = snapshot
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            os.chmod(path, mode | 0o200)
        path.write_bytes(content)
        os.chmod(path, mode)


def _run_pytest(workspace: str, repro: str, timeout_s: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", repro],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


@register_node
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
                "test_timeout_s": {"type": "number", "default": 60, "minimum": 1, "maximum": 600},
            },
            "required": ["workspace", "repro_path", "patch_unified", "allowlist"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        return await asyncio.to_thread(self._execute_sync, inputs)

    def _execute_sync(self, inputs: Dict[str, Any]) -> NodeResult:
        workspace = Path(str(inputs["workspace"])).expanduser().resolve()
        repro_path = Path(str(inputs["repro_path"])).expanduser().resolve()
        if not workspace.is_dir():
            raise AntiCheatViolation(f"workspace is not a directory: {workspace}")
        if not repro_path.is_relative_to(workspace):
            raise AntiCheatViolation("repro_path must stay inside workspace")
        repro = str(repro_path)
        patch = str(inputs["patch_unified"])
        allowlist = {_safe_patch_path(str(item)) for item in inputs.get("allowlist", [])}
        max_lines = max(1, int(inputs.get("max_diff_lines", 80)))
        timeout_s = min(600.0, max(1.0, float(inputs.get("test_timeout_s", 60))))

        touched = _parse_unified_files(patch)
        if not touched:
            raise AntiCheatViolation("patch contains no file headers")
        if not allowlist.issuperset(touched):
            outside = sorted(set(touched) - allowlist)
            raise AntiCheatViolation(f"patch touches files outside allowlist: {outside!r}")
        repro_relative = repro_path.relative_to(workspace).as_posix()
        if repro_relative in touched:
            raise AntiCheatViolation("patch rewrites the repro file — refused")
        if _count_diff_lines(patch) > max_lines:
            raise AntiCheatViolation(f"diff exceeds max_diff_lines={max_lines}")
        for relative in touched:
            current = workspace
            for part in Path(relative).parts:
                current = current / part
                if current.is_symlink():
                    raise AntiCheatViolation(f"patch path traverses a symlink: {relative}")

        snapshots = _snapshot_files(workspace, touched)
        snapshots[repro_relative] = (repro_path.read_bytes(), repro_path.stat().st_mode)
        repro_sha = hash_file(repro)
        lock_file(repro)
        try:
            red = _run_pytest(str(workspace), repro, timeout_s)
        except subprocess.TimeoutExpired:
            _restore_snapshots(workspace, snapshots)
            return self._failure(-1, -1, repro_sha, "red_test_timeout")
        if red.returncode != 1:
            logger.warning("red-first: repro not red initially (exit=%d)", red.returncode)
            _restore_snapshots(workspace, snapshots)
            return self._failure(red.returncode, -1, repro_sha, "repro_not_red_initially")

        try:
            _apply_unified(str(workspace), patch, timeout_s)
        except subprocess.TimeoutExpired:
            _restore_snapshots(workspace, snapshots)
            return self._failure(1, -1, repro_sha, "patch_apply_timeout")
        except subprocess.CalledProcessError as exc:
            _restore_snapshots(workspace, snapshots)
            return self._failure(1, -1, repro_sha, f"patch_apply_failed: {exc.stderr[:200]}")

        try:
            green = _run_pytest(str(workspace), repro, timeout_s)
        except subprocess.TimeoutExpired:
            _restore_snapshots(workspace, snapshots)
            return self._failure(1, -1, repro_sha, "green_test_timeout")
        try:
            repro_unchanged = hash_file(repro) == repro_sha
        except OSError as exc:
            logger.warning("red-first: repro unreadable after green test: %s", exc)
            repro_unchanged = False
        accepted = green.returncode == 0 and repro_unchanged
        if not accepted:
            _restore_snapshots(workspace, snapshots)
        refusal = "" if accepted else "green_not_zero" if green.returncode != 0 else "repro_changed_or_missing"
        logger.info(f"red-first verification completed: accepted={accepted} green_exit={green.returncode}")
        return NodeResult(
            status=NodeStatus.SUCCESS if accepted else NodeStatus.FAILED,
            data={
                "accepted": accepted,
                "red_exit_code": 1,
                "green_exit_code": green.returncode,
                "repro_sha256": repro_sha,
                "repro_locked": True,
                "refusal": refusal,
            },
        )

    @staticmethod
    def _failure(red_code: int, green_code: int, repro_sha: str, refusal: str) -> NodeResult:
        logger.warning(f"red-first verification refused: {refusal}")
        return NodeResult(
            status=NodeStatus.FAILED,
            data={
                "accepted": False,
                "red_exit_code": red_code,
                "green_exit_code": green_code,
                "repro_sha256": repro_sha,
                "repro_locked": True,
                "refusal": refusal,
            },
        )
