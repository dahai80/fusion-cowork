# issue #794: memory lease binding — order holds a lease while its line runs;
# revoke → PAUSED_BY_LEASE, renew → resume. Lease source is fusion-supervisor
# (UDS JSON-RPC lease.acquire/renew/release/state, see fusion-supervisor
# src/rpc/schema.rs). A local in-process backend mirrors the semantics for
# offline runs and tests — env FUSION_FACTORY_LEASE_BACKEND=local, or the
# supervisor socket missing/absent backend selects it automatically.

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

ACQUIRE_DENIED = "DENIED"
ACQUIRE_GRANTED = "GRANTED"


class LeaseDenied(Exception):
    pass


class LeaseError(Exception):
    pass


class LocalLeaseBackend:
    # in-process mirror of the supervisor lease semantics: budget-capped
    # grants, TTL renewal, revoke pauses holders. Single-process only.
    def __init__(self, memory_budget_mb: int = 8192):
        self._budget = memory_budget_mb
        self._grants: Dict[str, Dict[str, Any]] = {}
        self._revoked: set = set()

    async def acquire(self, lease_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        need = int(params.get("memory_budget_mb", 0) or 0)
        used = sum(int(g.get("memory_budget_mb", 0) or 0) for g in self._grants.values())
        if used + need > self._budget or lease_id in self._revoked:
            logger.warning(f"local lease DENIED lease={lease_id} need={need} used={used} budget={self._budget}")
            return {"status": ACQUIRE_DENIED, "reason": "watermark"}
        self._grants[lease_id] = {
            **params,
            "granted_at": time.time(),
            "expires_at": time.time() + params.get("ttl_ms", 30000) / 1000,
        }
        logger.info(f"local lease GRANTED lease={lease_id} budget_mb={need}")
        return {"status": ACQUIRE_GRANTED, "lease_id": lease_id, "expires_at": self._grants[lease_id]["expires_at"]}

    async def renew(self, lease_id: str, ttl_ms: int) -> Dict[str, Any]:
        if lease_id in self._revoked or lease_id not in self._grants:
            return {"status": "REVOKED"}
        self._grants[lease_id]["expires_at"] = time.time() + ttl_ms / 1000
        return {"status": "RENEWED", "expires_at": self._grants[lease_id]["expires_at"]}

    async def release(self, lease_id: str) -> Dict[str, Any]:
        self._grants.pop(lease_id, None)
        logger.info(f"local lease RELEASED lease={lease_id}")
        return {"status": "RELEASED"}

    async def revoke(self, lease_id: str) -> Dict[str, Any]:
        self._revoked.add(lease_id)
        return {"status": "REVOKED"}

    async def state(self, lease_id: str) -> Optional[Dict[str, Any]]:
        if lease_id in self._revoked:
            return {"state": "REVOKED"}
        return self._grants.get(lease_id)


class SupervisorLeaseBackend:
    # UDS JSON-RPC client for /tmp/fusion-sv.sock (fusion-supervisor lease.*).
    def __init__(self, socket_path: str):
        self.socket_path = socket_path
        self._seq = 0

    async def _rpc(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self._seq += 1
        req = json.dumps({"jsonrpc": "2.0", "id": self._seq, "method": method, "params": params}) + "\n"
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.socket_path), timeout=5)
        except (TimeoutError, OSError) as e:
            raise LeaseError(f"supervisor lease socket unreachable at {self.socket_path}: {type(e).__name__}") from e
        try:
            writer.write(req.encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=10)
        except TimeoutError as e:
            raise LeaseError(f"supervisor lease rpc timeout: {method}") from e
        finally:
            writer.close()
        if not line:
            raise LeaseError(f"supervisor lease rpc empty reply: {method}")
        try:
            resp = json.loads(line.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise LeaseError(f"supervisor lease rpc non-JSON reply: {method}") from e
        if "error" in resp:
            raise LeaseError(f"supervisor lease rpc error: {resp['error']}")
        return resp.get("result") or {}

    async def acquire(self, lease_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        result = await self._rpc(
            "lease.acquire",
            {
                "role": params.get("role", "sandbox"),
                "requested_mode": params.get("mode", "FACTORY_MODE"),
                "memory_budget_mb": params.get("memory_budget_mb", 8192),
                "ttl_ms": params.get("ttl_ms", 30000),
                "priority": params.get("priority", 20),
                "holder": lease_id,
            },
        )
        status = str(result.get("status", ACQUIRE_DENIED)).upper()
        if status == ACQUIRE_DENIED:
            logger.warning(f"supervisor lease DENIED lease={lease_id} result={result}")
            return {"status": ACQUIRE_DENIED, "reason": result.get("reason", "watermark")}
        return {
            "status": ACQUIRE_GRANTED,
            "lease_id": result.get("lease_id", lease_id),
            "expires_at": result.get("expires_at"),
        }

    async def renew(self, lease_id: str, ttl_ms: int) -> Dict[str, Any]:
        result = await self._rpc("lease.renew", {"holder": lease_id, "ttl_ms": ttl_ms})
        return {"status": str(result.get("status", "REVOKED")).upper(), "expires_at": result.get("expires_at")}

    async def release(self, lease_id: str) -> Dict[str, Any]:
        result = await self._rpc("lease.release", {"holder": lease_id})
        return {"status": str(result.get("status", "RELEASED")).upper()}

    async def revoke(self, lease_id: str) -> Dict[str, Any]:
        return {"status": "UNSUPPORTED"}

    async def state(self, lease_id: str) -> Optional[Dict[str, Any]]:
        return await self._rpc("lease.state", {"holder": lease_id})


def make_lease_backend(memory_lease_cfg: Dict[str, Any]) -> Any:
    backend = os.environ.get("FUSION_FACTORY_LEASE_BACKEND", "").strip().lower()
    socket_path = str(memory_lease_cfg.get("socket_path", "/tmp/fusion-sv.sock"))
    if backend == "local" or (not backend and not os.path.exists(socket_path)):
        if backend != "local":
            logger.info(f"supervisor lease socket absent at {socket_path}, using local lease backend")
        return LocalLeaseBackend(int(memory_lease_cfg.get("memory_budget_mb", 8192)))
    return SupervisorLeaseBackend(socket_path)
