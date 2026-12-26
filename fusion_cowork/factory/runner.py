# issue #794: FactoryLineRunner — executes the 6 standard stations of the
# factory line proposal atop the existing DAG engine. Stations are functions
# on the runner; a station executor callback (default: no-op stub that tests
# replace) performs the actual build/deliver work so the runner stays a
# deterministic state machine. Verify-then-advance: the verify station gates
# deliver; retries are bounded by execution.max_retries. Lease revoke at any
# station boundary pauses the line (PAUSED_BY_LEASE) — resume renews.

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .config import STATION_NAMES, FactoryLineConfig
from .lease import ACQUIRE_DENIED, LeaseError, make_lease_backend
from .trace import TraceRecordBuilder, new_trace_id, persist_trace, spec_hash

logger = logging.getLogger(__name__)

LINE_RUNNING = "running"
LINE_PAUSED_BY_LEASE = "PAUSED_BY_LEASE"
LINE_DONE = "done"
LINE_FAILED = "failed"

StationExecutor = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]


async def _default_station_executor(station: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
    logger.info(f"factory station {station} default executor (no-op) trace={ctx.get('trace_id')}")
    return {"ok": True, "detail": {"station": station, "noop": True}}


class FactoryLineRunner:
    def __init__(
        self,
        config: FactoryLineConfig,
        order_store: Any = None,
        station_executor: Optional[StationExecutor] = None,
        lease_backend: Any = None,
        op_journal: Any = None,
    ):
        self.config = config
        self.store = order_store
        self.executor = station_executor or _default_station_executor
        self.lease = lease_backend or make_lease_backend(config.lease)
        self.journal = op_journal
        self._lease_revoked = False
        self._station_paused = False

    # ── pause controls (station-level) ──

    def pause(self) -> None:
        self._station_paused = True
        logger.info("factory line pause requested (takes effect at next station boundary)")

    def resume(self) -> None:
        self._station_paused = False

    def revoke_lease(self, lease_id: str) -> None:
        # supervisor-side revocation mirror (local backend / tests)
        self._lease_revoked = True
        logger.warning(f"factory line lease revoked: {lease_id} → line will pause at next station boundary")

    # ── stations ──

    async def _project_station(
        self, order_no: str, station: str, logical_step_id: str, operation_key: str, event_seq: int
    ) -> None:
        if self.store is None:
            return
        try:
            await self.store.apply_projection(
                order_no,
                [
                    {
                        "station": station,
                        "logical_step_id": logical_step_id,
                        "operation_key": operation_key,
                        "event_seq": event_seq,
                    }
                ],
                last_event_seq=event_seq,
            )
        except Exception as e:
            logger.error(f"factory station {station} projection failed for {order_no}: {type(e).__name__}: {e}")
            raise

    async def _station_accept(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        issue_body = str(ctx.get("issue_body", "")).strip()
        task_type = str(ctx.get("task_type", "")).strip()
        if not issue_body or not str(ctx.get("issue_ref", "")).strip():
            return {"ok": False, "detail": {"reason": "missing_issue_body_or_ref"}}
        if task_type not in self.config.allowed_task_types:
            return {
                "ok": False,
                "detail": {"reason": f"task_type {task_type!r} not allowed", "allowed": self.config.allowed_task_types},
            }
        ctx["spec_hash"] = spec_hash(issue_body)
        ctx.setdefault("trace_id", new_trace_id())
        ctx.setdefault("space_id", f"{self.config.repo}:issue-{ctx.get('issue_number', 'N')}")
        return {
            "ok": True,
            "detail": {"spec_hash": ctx["spec_hash"], "trace_id": ctx["trace_id"], "space_id": ctx["space_id"]},
        }

    async def _station_lease(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        lease_id = f"factory:{ctx['space_id']}"
        params = {**self.config.lease, "ttl_ms": self.config.lease.get("ttl_ms", 30000)}
        grant = await self.lease.acquire(lease_id, params)
        if grant.get("status") == ACQUIRE_DENIED:
            return {"ok": False, "detail": {"reason": "lease_denied", "why": grant.get("reason", "watermark")}}
        ctx["lease_id"] = lease_id
        ctx["lease_expires_at"] = grant.get("expires_at")
        if self.store is not None:
            await self.store.bind_lease(ctx["order_no"], lease_id, LINE_RUNNING)
        return {"ok": True, "detail": {"lease_id": lease_id}}

    async def _station_build(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        # Production registration gate (V2.2.1 Task 19): the production run
        # must be registered (frozen version, isolation, owner) before any
        # build attempt is dispatched. Failure is fail-visible and blocks
        # all build attempts.
        registration = await self.executor("production_register", ctx)
        if not registration.get("ok"):
            logger.error(f"factory production registration rejected: {registration.get('detail')}")
            return {
                "ok": False,
                "detail": {"reason": "production_register_failed", "registration": registration.get("detail", {})},
            }
        ctx["production_registration"] = registration.get("detail", {})
        last: Dict[str, Any] = {"ok": False, "detail": {"reason": "no_attempts"}}
        for attempt in range(1, self.config.max_retries + 1):
            result = await self.executor("build", ctx)
            tokens = result.get("tokens") or {}
            ctx.setdefault("_trace_steps", []).append(("build", result.get("detail", {}), tokens))
            if result.get("ok"):
                ctx["attempts"] = attempt
                return {"ok": True, "detail": {"attempts": attempt, **result.get("detail", {})}}
            last = result
            logger.warning(f"factory build attempt {attempt}/{self.config.max_retries} failed: {result.get('detail')}")
        return {
            "ok": False,
            "detail": {
                "reason": "build_retries_exhausted",
                "attempts": self.config.max_retries,
                "last": last.get("detail", {}),
            },
        }

    async def _station_verify(self, ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
        checks: List[Dict[str, Any]] = []
        for cmd in self.config.verify_commands:
            started = time.time()
            proc = await asyncio.create_subprocess_shell(
                cmd["cmd"],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=ctx.get("worktree_path") or None,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=self.config.step_timeout_sec)
            except TimeoutError:
                proc.kill()
                checks.append(
                    {
                        "name": cmd["name"],
                        "cmd": cmd["cmd"],
                        "passed": False,
                        "duration_sec": round(time.time() - started, 2),
                        "output_tail": "timeout",
                    }
                )
                continue
            checks.append(
                {
                    "name": cmd["name"],
                    "cmd": cmd["cmd"],
                    "passed": proc.returncode == 0,
                    "duration_sec": round(time.time() - started, 2),
                    "output_tail": (out or b"").decode("utf-8", "replace")[-2000:],
                }
            )
        ctx["checks"] = checks
        ctx["ci_passed"] = all(c["passed"] for c in checks) if checks else False
        ctx["first_pass_ci"] = bool(ctx.get("ci_passed") and ctx.get("attempts", 1) == 1)
        return checks

    async def _station_deliver(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        result = await self.executor("deliver", ctx)
        released = False
        try:
            await self.lease.release(ctx["lease_id"])
            released = True
        except LeaseError as e:
            logger.error(f"lease release failed for {ctx['lease_id']}: {e}")
        if self.store is not None and released:
            await self.store.settle_line(ctx["order_no"], LINE_DONE if result.get("ok") else LINE_FAILED)
        return {**result, "detail": {**result.get("detail", {}), "lease_released": released}}

    async def _station_flywheel(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        task = {
            "repo": self.config.repo,
            "base_commit": str(ctx.get("base_commit", "")),
            "issue_ref": str(ctx.get("issue_ref", "")),
            "task_type": str(ctx.get("task_type", "")),
            "spec_hash": ctx["spec_hash"],
        }
        runtime = {
            "harness_version": str(ctx.get("harness_version", "")),
            "model_id": self.config.model_routing.get("coder", ""),
            "adapter_id": self.config.model_routing.get("adapter_id", ""),
            "canary_group": str(ctx.get("canary_group", "")),
            "lease_id": ctx["lease_id"],
        }
        builder = TraceRecordBuilder(ctx["trace_id"], ctx["space_id"], task, runtime)
        for station, detail, tokens in ctx.get("_trace_steps", []):
            builder.add_step(station, detail, tokens or None)
        builder.set_verification(
            ci_passed=bool(ctx.get("ci_passed")),
            first_pass_ci=bool(ctx.get("first_pass_ci")),
            retry_count=int(ctx.get("attempts", 1)) - 1,
            checks=ctx.get("checks", []),
            final_diff_ref=str(ctx.get("final_diff_ref", "")),
        )
        builder.set_human_feedback(
            str(ctx.get("pr_status", "none")), int(ctx.get("human_touches", 0)), str(ctx.get("rejection_reason", ""))
        )
        ctx["token_metrics"] = builder.record["token_metrics"]
        path = persist_trace(builder)
        ctx["trace_path"] = str(path)
        return {"ok": True, "detail": {"trace_path": str(path)}}

    _STATIONS = {
        "accept": _station_accept,
        "lease": _station_lease,
        "build": _station_build,
        "verify": _station_verify,
        "deliver": _station_deliver,
        "flywheel": _station_flywheel,
    }

    # ── main loop ──

    async def run(self, ctx: Dict[str, Any], start_from: int = 0) -> Dict[str, Any]:
        order_no = str(ctx.get("order_no", ""))
        ctx.setdefault("_trace_steps", [])
        total_deadline = time.time() + self.config.total_timeout_sec
        for idx in range(start_from, len(STATION_NAMES)):
            station = STATION_NAMES[idx]
            if time.time() > total_deadline:
                logger.error(f"factory line total timeout at station {station}")
                if self.store is not None and order_no:
                    await self.store.settle_line(order_no, LINE_FAILED)
                return {**ctx, "line_state": LINE_FAILED, "failed_station": station, "reason": "total_timeout"}
            if self._station_paused:
                logger.info(f"factory line paused before station {station}")
                return {**ctx, "line_state": LINE_PAUSED_BY_LEASE, "paused_station": station, "reason": "station_pause"}
            if self._lease_revoked:
                logger.warning(f"factory line lease revoked before station {station}")
                self._lease_revoked = False
                if self.store is not None and order_no:
                    await self.store.mark_paused_by_lease(order_no, station)
                return {**ctx, "line_state": LINE_PAUSED_BY_LEASE, "paused_station": station, "reason": "lease_revoked"}
            handler = self._STATIONS[station]
            try:
                if self.journal is not None and order_no:
                    # issue #808: journal-first execution — STEP_INTENT before the station
                    # effect, STEP_COMPLETED after; a completed operation key replays its
                    # recorded result (zero duplicate effects), a same-key/different-payload
                    # request fails visibly instead of silently double-executing
                    from .op_journal import DuplicateOperationKey

                    logical_step_id = str((ctx.get("_logical_steps") or {}).get(station) or station)
                    request_payload = {k: v for k, v in ctx.items() if not str(k).startswith("_")}
                    try:
                        entry = await self.journal.record_intent(order_no, station, logical_step_id, request_payload)
                    except DuplicateOperationKey as e:
                        logger.error(f"factory station {station} duplicate operation key: {e}")
                        if self.store is not None:
                            await self.store.settle_line(order_no, LINE_FAILED)
                        return {
                            **ctx,
                            "line_state": LINE_FAILED,
                            "failed_station": station,
                            "detail": {"error": f"duplicate_operation_key: {e}"},
                        }
                    if entry.get("replay"):
                        logger.info(f"factory station {station} replayed from journal (idempotent hit)")
                        ctx.update(entry.get("ctx_delta") or {})
                        result = entry.get("result")
                        # issue #859: replayed stations project into the order store
                        # atomically with the audit append (single transaction)
                        if result is not None:
                            await self._project_station(
                                order_no, station, logical_step_id, entry["operation_key"], int(entry["event_seq"] or 0)
                            )
                    else:
                        pre_keys = set(ctx.keys())
                        result = await handler(self, ctx)  # type: ignore[arg-type]
                        ctx_delta = {k: ctx[k] for k in ctx.keys() - pre_keys}
                        await self.journal.record_completed(entry["operation_key"], result, ctx_delta)
                        # issue #859: project each completed station into the order store
                        # atomically with the audit append (single transaction)
                        await self._project_station(
                            order_no, station, logical_step_id, entry["operation_key"], int(entry["event_seq"] or 0)
                        )
                else:
                    result = await handler(self, ctx)  # type: ignore[arg-type]
            except LeaseError as e:
                logger.error(f"factory station {station} lease error: {e}")
                if self.store is not None and order_no:
                    await self.store.mark_paused_by_lease(order_no, station)
                return {
                    **ctx,
                    "line_state": LINE_PAUSED_BY_LEASE,
                    "paused_station": station,
                    "reason": f"lease_error: {e}",
                }
            except Exception as e:
                logger.error(f"factory station {station} raised: {type(e).__name__}: {e}")
                if self.store is not None and order_no and station != "lease":
                    await self.store.settle_line(order_no, LINE_FAILED)
                return {
                    **ctx,
                    "line_state": LINE_FAILED,
                    "failed_station": station,
                    "detail": {"error": f"{type(e).__name__}: {e}"},
                }
            if station == "verify":
                ok = bool(ctx.get("ci_passed"))
                detail = {"checks": ctx.get("checks", [])}
            else:
                ok = bool(result.get("ok"))
                detail = result.get("detail", {})
            logger.info(f"factory station {station} {'ok' if ok else 'FAILED'}: {str(detail)[:200]}")
            if not ok:
                if self.store is not None and order_no and station != "lease":
                    await self.store.settle_line(order_no, LINE_FAILED)
                return {**ctx, "line_state": LINE_FAILED, "failed_station": station, "detail": detail}
        return {**ctx, "line_state": LINE_DONE}
