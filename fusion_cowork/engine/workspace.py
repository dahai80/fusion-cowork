# issue #776: per-run workspace directory — file-centric run context (Cowork
# parity P1). The engine creates <base>/<execution_id>/ at run start and exposes
# it to nodes through the run_workspace_var ContextVar (set/reset around node
# execution, same plumbing as the #775 rollback run ids). Nodes opt in by
# reading current_workspace() when the user gave no explicit output path —
# file_output does this first. The web Files surface lists a run's workspace
# via safe_resolve (anti-traversal: the resolved path must stay under the run
# root). Opt-out: FUSION_COWORK_RUN_WORKSPACE=0 (conftest pins it suite-wide so
# engine tests don't litter the home dir; workspace tests delenv to exercise
# default-ON, mirroring the #187 HITL pin pattern). Retention:
# cleanup_expired_workspaces removes terminal workspaces older than N days —
# wired into start.sh clean (default 7, FUSION_COWORK_WORKSPACE_RETENTION_DAYS).

from __future__ import annotations

import logging
import os
import shutil
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

run_workspace_var: ContextVar[Optional[str]] = ContextVar("run_workspace", default=None)

_MAX_LIST_ENTRIES = 500
_MAX_LIST_DEPTH = 4


def workspace_base() -> Path:
    explicit = os.environ.get("FUSION_COWORK_WORKSPACE_DIR")
    if explicit:
        return Path(explicit)
    web_dir = os.environ.get("FUSION_COWORK_WEB_DIR")
    if web_dir:
        return Path(web_dir) / "workspaces"
    return Path.home() / ".fusion-cowork" / "workspaces"


def workspace_dir(execution_id: str) -> Path:
    return workspace_base() / execution_id


def ensure_workspace(execution_id: str) -> Optional[Path]:
    if not execution_id:
        return None
    d = workspace_dir(execution_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def current_workspace() -> Optional[Path]:
    v = run_workspace_var.get()
    return Path(v) if v else None


def safe_resolve(execution_id: str, relpath: str = "") -> Path:
    # anti-traversal for the Files surface: the resolved path must stay under
    # the run's workspace root
    root = workspace_dir(execution_id).resolve()
    if not relpath:
        return root
    p = Path(relpath)
    if p.is_absolute():
        raise ValueError(f"absolute paths not allowed: {relpath}")
    resolved = (root / p).resolve()
    if resolved != root and not str(resolved).startswith(str(root) + os.sep):
        raise ValueError(f"path escapes the run workspace: {relpath}")
    return resolved


def list_workspace_files(execution_id: str, relpath: str = "") -> Dict:
    root = workspace_dir(execution_id)
    if not root.is_dir():
        raise FileNotFoundError(f"no workspace for run: {execution_id}")
    target = safe_resolve(execution_id, relpath)
    if not target.is_dir():
        raise ValueError(f"not a directory inside the workspace: {relpath}")
    entries: List[Dict] = []
    try:
        children = sorted(target.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower()))
    except OSError as e:
        raise ValueError(f"workspace directory unreadable: {e}") from e
    truncated = False
    for child in children:
        if len(entries) >= _MAX_LIST_ENTRIES:
            truncated = True
            break
        try:
            stat = child.stat()
        except OSError:
            continue
        entries.append(
            {
                "name": child.name,
                "path": str(child.relative_to(root)),
                "is_dir": child.is_dir(),
                "size": 0 if child.is_dir() else stat.st_size,
                "modified": stat.st_mtime,
            }
        )
    return {
        "execution_id": execution_id,
        "path": relpath,
        "entries": entries,
        "truncated": truncated,
        "root": str(root),
    }


def read_workspace_file(execution_id: str, relpath: str, max_bytes: int = 64 * 1024) -> Dict:
    # text preview for the Files surface; binary content is refused honestly
    target = safe_resolve(execution_id, relpath)
    if not target.is_file():
        raise FileNotFoundError(f"no such file in workspace: {relpath}")
    data = target.read_bytes()
    if len(data) > max_bytes:
        data = data[:max_bytes]
        truncated = True
    else:
        truncated = False
    # NUL-byte heuristic (same as git): valid-UTF-8 NUL padding is still binary
    if b"\x00" in data[:8192]:
        raise ValueError(f"binary file, preview unavailable: {relpath}") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"binary file, preview unavailable: {relpath}") from None
    return {
        "execution_id": execution_id,
        "path": relpath,
        "content": text,
        "truncated": truncated,
        "size": target.stat().st_size,
    }


def cleanup_expired_workspaces(retention_days: int = 7) -> List[str]:
    # terminal-run workspaces older than retention_days are removed
    base = workspace_base()
    if not base.is_dir() or retention_days <= 0:
        return []
    cutoff = time.time() - retention_days * 86400
    removed: List[str] = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        try:
            if child.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(child)
            removed.append(child.name)
        except OSError as e:
            logger.warning(f"workspace cleanup failed for {child}: {e}")
    if removed:
        logger.info(
            f"expired {len(removed)} run workspaces (>{retention_days}d): {removed[:5]}{'…' if len(removed) > 5 else ''}"
        )
    return removed
