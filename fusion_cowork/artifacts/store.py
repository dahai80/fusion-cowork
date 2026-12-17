# Core Artifact Blob Store (issue #833): tenant-isolated blob storage with
# streaming put/read, soft delete, claim, and orphan TTL garbage collection.
# Consumers must never read the artifact directory directly — every access
# goes through this store (HTTP surface: /v1/artifacts in server/web_api.py).

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

logger = logging.getLogger(__name__)

_ARTIFACT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_READ_CHUNK = 64 * 1024
_DEFAULT_MAX_BYTES = 100 * 1024 * 1024
_DEFAULT_ORPHAN_TTL_HOURS = 72


class ArtifactNotFound(KeyError):
    pass


class ArtifactForbidden(PermissionError):
    pass


class ArtifactTooLarge(ValueError):
    pass


class ArtifactStore:
    def __init__(
        self,
        root: Path | None = None,
        max_bytes: int | None = None,
        orphan_ttl_hours: float | None = None,
    ):
        self.root = Path(root) if root else default_root()
        self.max_bytes = int(max_bytes) if max_bytes else _max_bytes_from_env()
        self.orphan_ttl_seconds = (
            float(orphan_ttl_hours) * 3600 if orphan_ttl_hours is not None else _ttl_seconds_from_env()
        )
        self._lock = asyncio.Lock()

    async def put(self, tenant_id: str, payload: bytes | AsyncIterator[bytes], content_type: str = "") -> dict:
        _check_tenant(tenant_id)
        artifact_id = uuid.uuid4().hex
        tenant_dir = self.root / tenant_id
        tenant_dir.mkdir(parents=True, exist_ok=True)
        blob_path = tenant_dir / artifact_id
        meta_path = tenant_dir / f"{artifact_id}.json"
        sha = hashlib.sha256()
        size = 0
        try:
            with blob_path.open("wb") as fh:
                if isinstance(payload, bytes):
                    chunks: Any = (payload,)
                else:
                    chunks = payload
                async for chunk in _aiter(chunks):
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise ArtifactTooLarge("artifact chunk must be bytes")
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ArtifactTooLarge(f"artifact exceeds {self.max_bytes} bytes")
                    sha.update(chunk)
                    fh.write(chunk)
        except BaseException:
            blob_path.unlink(missing_ok=True)
            raise
        created_at = time.time()
        meta = {
            "artifact_id": artifact_id,
            "tenant_id": tenant_id,
            "size": size,
            "sha256": sha.hexdigest(),
            "content_type": content_type,
            "created_at": created_at,
            "claimed": False,
            "deleted": False,
        }
        async with self._lock:
            meta_path.write_text(json.dumps(meta))
        logger.info("artifact stored: tenant=%s id=%s size=%s sha256=%s", tenant_id, artifact_id, size, meta["sha256"])
        return {k: meta[k] for k in ("artifact_id", "size", "sha256", "content_type", "created_at")}

    def meta(self, artifact_id: str, tenant_id: str) -> dict:
        _check_tenant(tenant_id)
        _check_artifact_id(artifact_id)
        meta_path = self.root / tenant_id / f"{artifact_id}.json"
        if not meta_path.is_file():
            # cross-tenant probe: the artifact exists but belongs to another
            # tenant -> forbidden (issue #833 requires 403, not 404)
            if any(self.root.glob(f"*/{artifact_id}.json")):
                raise ArtifactForbidden(artifact_id)
            raise ArtifactNotFound(artifact_id)
        meta = json.loads(meta_path.read_text())
        if meta.get("deleted"):
            raise ArtifactNotFound(artifact_id)
        return meta

    async def read_chunks(self, artifact_id: str, tenant_id: str) -> AsyncIterator[bytes]:
        meta = self.meta(artifact_id, tenant_id)
        blob_path = self.root / meta["tenant_id"] / artifact_id
        with blob_path.open("rb") as fh:
            while True:
                chunk = await asyncio.to_thread(fh.read, _READ_CHUNK)
                if not chunk:
                    break
                yield chunk

    def delete(self, artifact_id: str, tenant_id: str) -> dict:
        # soft delete: blob bytes removed, tombstone meta retained so the
        # GC can reap it after the orphan TTL
        meta = self.meta(artifact_id, tenant_id)
        blob_path = self.root / meta["tenant_id"] / artifact_id
        meta_path = self.root / meta["tenant_id"] / f"{artifact_id}.json"
        meta["deleted"] = True
        meta["deleted_at"] = time.time()
        meta_path.write_text(json.dumps(meta))
        blob_path.unlink(missing_ok=True)
        logger.info("artifact soft-deleted: tenant=%s id=%s", tenant_id, artifact_id)
        return {"artifact_id": artifact_id, "deleted": True}

    def claim(self, artifact_id: str, tenant_id: str) -> dict:
        meta = self.meta(artifact_id, tenant_id)
        meta_path = self.root / meta["tenant_id"] / f"{artifact_id}.json"
        meta["claimed"] = True
        meta["claimed_at"] = time.time()
        meta_path.write_text(json.dumps(meta))
        logger.info("artifact claimed: tenant=%s id=%s", tenant_id, artifact_id)
        return {"artifact_id": artifact_id, "claimed": True}

    def gc(self, now: float | None = None) -> list[str]:
        # remove artifacts (live or tombstoned) that are unclaimed and older
        # than the orphan TTL; claimed artifacts are never collected here
        now = time.time() if now is None else now
        removed: list[str] = []
        if not self.root.is_dir():
            return removed
        for meta_path in self.root.glob("*/*.json"):
            try:
                meta = json.loads(meta_path.read_text())
            except (OSError, ValueError) as exc:
                logger.warning("artifact gc skipping unreadable meta %s: %s", meta_path, exc)
                continue
            age = now - float(meta.get("created_at") or 0)
            if age < self.orphan_ttl_seconds or meta.get("claimed"):
                continue
            artifact_id = str(meta.get("artifact_id") or "")
            tenant_id = str(meta.get("tenant_id") or "")
            if not _ARTIFACT_ID_RE.match(artifact_id) or not _TENANT_RE.match(tenant_id):
                continue
            (self.root / tenant_id / artifact_id).unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            removed.append(artifact_id)
        if removed:
            logger.info("artifact gc removed %d orphan(s): %s", len(removed), removed)
        return removed


async def _aiter(source: Any) -> AsyncIterator[bytes]:
    if hasattr(source, "__aiter__"):
        async for chunk in source:
            yield chunk
    else:
        for chunk in source:
            yield chunk


def _check_tenant(tenant_id: str) -> None:
    if not isinstance(tenant_id, str) or not _TENANT_RE.match(tenant_id):
        raise ArtifactForbidden(f"invalid tenant id: {tenant_id!r}")


def _check_artifact_id(artifact_id: str) -> None:
    if not isinstance(artifact_id, str) or not _ARTIFACT_ID_RE.match(artifact_id):
        raise ArtifactNotFound(artifact_id)


def default_root() -> Path:
    env_dir = os.environ.get("FUSION_COWORK_ARTIFACTS_DIR")
    if env_dir:
        return Path(env_dir)
    fusion_home = os.environ.get("FUSION_HOME")
    if fusion_home:
        return Path(fusion_home) / "data" / "cowork" / "artifacts"
    return Path.home() / ".fusion-cowork" / "artifacts"


def _max_bytes_from_env() -> int:
    raw = os.environ.get("FUSION_COWORK_ARTIFACT_MAX_BYTES")
    try:
        return int(raw) if raw else _DEFAULT_MAX_BYTES
    except ValueError:
        logger.warning("invalid FUSION_COWORK_ARTIFACT_MAX_BYTES=%r, using default", raw)
        return _DEFAULT_MAX_BYTES


def _ttl_seconds_from_env() -> float:
    raw = os.environ.get("FUSION_COWORK_ARTIFACT_ORPHAN_TTL_HOURS")
    try:
        return float(raw) * 3600 if raw else _DEFAULT_ORPHAN_TTL_HOURS * 3600
    except ValueError:
        logger.warning("invalid FUSION_COWORK_ARTIFACT_ORPHAN_TTL_HOURS=%r, using default", raw)
        return _DEFAULT_ORPHAN_TTL_HOURS * 3600
