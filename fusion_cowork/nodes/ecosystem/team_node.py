# Issue #964: managed team execution via Studio's dedicated authenticated API.
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from threading import get_ident
from typing import Any

import httpx

from fusion_cowork._loopback_http import loopback_async_client

from ...engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus, register_node
from ...engine.rollback import run_ids_var
from ...engine.workflow import interrupt_on_workflow_cancel

logger = logging.getLogger(__name__)

# product-level call (roadmap §6): team_call drives agent-studio team members.
# In-process kernel TeamRuntime would run Cowork subagents instead.
_DEFAULT_BASE_URL = "http://127.0.0.1:11442"
_BASE = "/v1/team-executions"
_SCHEMA = "team.execution.v1"
_BRIEF_TEXT = ("objective", "output_format", "tool_guidance", "boundaries")
_BRIEF_LIMITS = ("token_budget", "concurrency", "depth")
_EXECUTION_LISTS = ("blocked_by", "artifact_refs", "tools")
_POLL_INTERVAL = 2.0
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_FAILURES = frozenset(
    {
        "invalid_input",
        "denied",
        "conflict",
        "budget_exhausted",
        "dependency_unavailable",
        "engine_failed",
        "cancelled",
        "outcome_unknown",
    }
)
_ACTIVE = frozenset({"pending", "running", "cancelling"})
_TERMINAL = frozenset({"completed", "failed", "cancelled", "awaiting_review", "outcome_unknown"})
_ALIASES = {"done": "completed", "canceled": "cancelled", "in_progress": "running"}
_RECONCILE_TIMEOUT = 5.0
_SUBMISSION_FIELDS = (
    "team",
    "member",
    "task_id",
    "idempotency_key",
    "work_item_id",
    "attempt_id",
    "stage_id",
    "workflow_run_id",
)
_local_studio_thread: ContextVar[int | None] = ContextVar("local_studio_thread", default=None)
_studio_resume: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar("studio_resume", default=None)
LOCAL_STUDIO_REQUIRED = "Managed Studio execution requires a trusted local Cowork entry point"


@contextmanager
def local_studio_access(enabled: bool):
    token = _local_studio_thread.set(get_ident() if enabled else None)
    try:
        yield
    finally:
        _local_studio_thread.reset(token)


@contextmanager
def studio_resume(steps: list[dict[str, Any]] | None):
    receipts = (
        None
        if steps is None
        else {
            step["node_id"]: step["output_data"]
            for step in steps
            if isinstance(step, dict)
            and isinstance(step.get("node_id"), str)
            and isinstance(step.get("output_data"), dict)
            and step["output_data"].get("idempotency_key")
        }
    )
    token = _studio_resume.set(receipts)
    try:
        yield
    finally:
        _studio_resume.reset(token)


def has_local_studio_access() -> bool:
    return _local_studio_thread.get() == get_ident()


def configured_studio_url() -> str:
    return (os.environ.get("FUSION_AGENT_STUDIO_URL", "").strip() or _DEFAULT_BASE_URL).rstrip("/")


def managed_studio_nodes(workflow: Any) -> list[BaseNode]:
    return [node for node in workflow.nodes.values() if getattr(node, "requires_local_studio", False)]


class _ExecutionError(Exception):
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


class _ExecutionNotFound(_ExecutionError):
    pass


def _invalid(message: str) -> _ExecutionError:
    return _ExecutionError("invalid_input", message)


def _unknown(message: str) -> _ExecutionError:
    return _ExecutionError("outcome_unknown", message)


def _brief(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid("brief must be an object")
    for field in _BRIEF_TEXT:
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise _invalid(f"brief.{field} must be a non-empty string")
    for field in _BRIEF_LIMITS:
        if type(value.get(field)) is not int or value[field] <= 0:
            raise _invalid(f"brief.{field} must be a positive integer")
    if value["depth"] > 3:
        raise _invalid("brief.depth must be at most 3")
    return value


async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    response = await client.request(method, path, **kwargs)
    if response.status_code in {401, 403}:
        raise _ExecutionError("denied", "Studio did not authorize the team operation")
    if response.status_code in {404, 405} and path == _BASE:
        raise _ExecutionError("dependency_unavailable", "Studio does not expose team.execution.v1")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not response.is_success:
        detail = body.get("detail") if isinstance(body, dict) else None
        category = detail.get("failure_category") if isinstance(detail, dict) else None
        if response.status_code == 404 and path == f"{_BASE}/by-key" and category == "invalid_input":
            raise _ExecutionNotFound(category, "Studio team execution not found")
        if isinstance(category, str) and category in _FAILURES:
            raise _ExecutionError(category, f"Studio team operation failed: {category}")
        raise _unknown(f"Studio returned HTTP {response.status_code}; reconcile the original execution")
    if not isinstance(body, dict) or body.get("schema", _SCHEMA) != _SCHEMA:
        raise _unknown("Unrecognized Studio team execution response")
    return body


def _status(body: dict[str, Any]) -> str:
    value = body.get("status")
    if not isinstance(value, str):
        raise _unknown("Studio team execution response has no status")
    status = _ALIASES.get(value, value)
    if status not in _ACTIVE | _TERMINAL:
        raise _unknown("Unrecognized Studio team execution status")
    return status


def _reference(body: dict[str, Any], expected_id: str = "") -> str:
    execution_id = body.get("execution_id")
    if not isinstance(execution_id, str) or not _ID.fullmatch(execution_id):
        raise _unknown("Studio team execution response has no valid execution ID")
    if expected_id and execution_id != expected_id:
        raise _unknown("Studio returned a different execution ID")
    path = f"{_BASE}/{execution_id}"
    if body.get("status_ref", path) != path:
        raise _unknown("Studio returned an invalid status reference")
    return path


def _outcome(body: dict[str, Any], context: dict[str, Any], review_required: bool) -> NodeResult:
    status = _status(body)
    source = body.get("result")
    result = {**body, **source} if isinstance(source, dict) else body
    summary = result.get("summary") or (source if isinstance(source, str) else "")
    summary = summary if isinstance(summary, str) else ""
    refs = result.get("artifact_refs")
    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
        ref = result.get("artifact_ref")
        refs = [ref] if isinstance(ref, str) and ref else []
    review_required = review_required or result.get("requires_independent_review") is True
    review_state = result.get("review_state", "none")
    category = result.get("failure_category")
    if status == "completed" and review_required and review_state != "approved":
        raise _unknown("Studio did not confirm the required independent review")
    if status == "completed" and category not in (None, ""):
        raise _unknown("Studio returned a contradictory completion result")
    if status == "cancelled":
        category = "cancelled"
    elif status == "awaiting_review":
        category = "conflict"
    elif status == "outcome_unknown" or status in _ACTIVE:
        category, status = "outcome_unknown", "outcome_unknown"
    elif status == "failed":
        category = category or "engine_failed"
        if not isinstance(category, str) or category not in _FAILURES:
            category, status = "outcome_unknown", "outcome_unknown"
    data = {
        **context,
        **{
            key: result[key]
            for key in ("task_id", "blocked_by", "trace_context", "evidence_refs", "usage", "sequence")
            if key in result
        },
        "status": status,
        "summary": summary,
        "artifact_refs": refs,
        "artifact_ref": refs[0] if refs else "",
        "requires_independent_review": review_required,
        "review_state": review_state,
        "failure_category": category,
    }
    if status == "awaiting_review":
        data["next_action"] = "await_independent_review"
    if category == "outcome_unknown":
        data["next_action"] = "reconcile"
    logger.info("Studio team execution id=%s status=%s category=%s", context.get("execution_id"), status, category)
    if status == "completed":
        return NodeResult(status=NodeStatus.SUCCESS, data=data, summary=summary)
    return NodeResult(
        status=NodeStatus.FAILED,
        data=data,
        error=f"Studio team execution: {category}",
        blocks_downstream=status in {"awaiting_review", "cancelled", "outcome_unknown"},
    )


@register_node
class TeamCallNode(BaseNode):
    name = "team_call"
    display_name = "团队调用"  # i18n: user-facing
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Run a managed Studio team member through the authenticated team execution API"
    allows_automatic_retry = False
    requires_local_studio = True
    icon = "👥"
    default_label = "团队调用"  # i18n: user-facing

    inputs = [
        # i18n: user-facing
        {"key": "team", "label": "团队名", "type": "string"},
        # i18n: user-facing
        {"key": "member", "label": "成员", "type": "string"},
        # i18n: user-facing
        {"key": "task_id", "label": "任务 ID", "type": "string"},
        {"key": "brief", "label": "brief", "type": "object"},
    ]
    outputs = [
        # i18n: user-facing
        {"key": "task_id", "label": "任务 ID", "type": "string"},
        # i18n: user-facing
        {"key": "status", "label": "任务状态", "type": "string"},
        # i18n: user-facing
        {"key": "summary", "label": "结果摘要", "type": "string"},
        # i18n: user-facing
        {"key": "artifact_ref", "label": "工件引用", "type": "string"},
        {"key": "execution_id", "label": "Execution ID", "type": "string"},
        {"key": "failure_category", "label": "Failure category", "type": "string"},
    ]

    def get_params_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                # i18n: user-facing
                "team": {"type": "string", "description": "团队名 (已 teams.register 的编制)"},
                "member": {"type": "string"},
                "task_id": {"type": "string"},
                "task_title": {"type": "string"},
                # i18n: user-facing
                "task_desc": {"type": "string", "description": "任务描述 (写入任务板)"},
                "work_item_id": {"type": "string"},
                "workflow_run_id": {"type": "string"},
                "stage_id": {"type": "string"},
                "attempt_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "mode": {"type": "string", "enum": ["run"], "default": "run"},
                "brief": {"type": "object", "required": [*_BRIEF_TEXT, *_BRIEF_LIMITS], "x-coerce": False},
                "requires_independent_review": {"type": "boolean", "default": False, "x-coerce": False},
                "trace_context": {"type": "object"},
                **{key: {"type": "array", "items": {"type": "string"}} for key in _EXECUTION_LISTS},
                "timeout": {
                    "type": "number",
                    # i18n: user-facing
                    "description": "等待任务终态的总超时秒数 (缺省 1800)",
                    "default": 1800.0,
                },
                # i18n: user-facing
                "poll_interval": {"type": "number", "description": "状态轮询间隔秒数", "default": _POLL_INTERVAL},
            },
            "required": ["team", "member", "task_title", "brief"],
        }

    def validate_config(self) -> list[str]:
        if "brief" in self.config.params:
            value = self.config.params["brief"]
            if not (isinstance(value, str) and re.fullmatch(r"\$\{(?:param|step|result)\.[^{}]+\}", value)):
                try:
                    _brief(value)
                except _ExecutionError as exc:
                    return [str(exc)]
        return []

    def _payload(self, inputs: dict[str, Any]) -> dict[str, Any]:
        configured = self.config.params
        # A default edge passes the prior stage's whole receipt. Its identifiers belong to that stage.
        if inputs.get("execution_id") and inputs.get("status_ref") == f"{_BASE}/{inputs['execution_id']}":
            inputs = {
                key: value
                for key, value in inputs.items()
                if key not in (*_SUBMISSION_FIELDS, "requires_independent_review")
            }
        params = {**configured, **inputs}
        if (params.get("mode") or "run") != "run":
            raise _invalid("Managed team execution supports run only; Web RPC writes are not available")
        if {"organization_id", "tenant_id", "workspace_id", "project_id"} & params.keys():
            raise _invalid("Team execution identity comes from the authorized Studio binding")
        for key in ("team", "member", "task_title"):
            if not isinstance(params.get(key), str) or not params[key].strip():
                raise _invalid(f"{key} is required")
        workflow_ids = run_ids_var.get()
        workflow_run_id, stage_id = workflow_ids or (params.get("workflow_run_id"), params.get("stage_id"))
        if not workflow_run_id or not stage_id:
            raise _invalid("workflow_run_id and stage_id are required outside a workflow run")
        trace = params.get("trace_context", {})
        if not isinstance(trace, dict):
            raise _invalid("trace_context must be an object")
        minimum_review = configured.get("requires_independent_review", False)
        review = inputs.get("requires_independent_review", False)
        if type(review) is not bool or type(minimum_review) is not bool:
            raise _invalid("requires_independent_review must be a boolean")
        review = minimum_review or review
        attempt = params.get("attempt_id") or "a1"
        work_item = params.get("work_item_id") or trace.get("work_item_id") or workflow_run_id
        slot = [params["team"], workflow_run_id, stage_id, attempt, params["member"]]
        digest = hashlib.sha256(json.dumps(slot, separators=(",", ":")).encode()).hexdigest()
        payload = {
            "schema": _SCHEMA,
            "team": params["team"],
            "member": params["member"],
            "title": params["task_title"],
            "detail": params.get("task_desc", ""),
            "workflow_run_id": workflow_run_id,
            "stage_id": stage_id,
            "attempt_id": attempt,
            "work_item_id": work_item,
            "task_id": params.get("task_id") or f"cw-{digest}",
            "idempotency_key": params.get("idempotency_key") or f"cw-{digest}",
            "brief": _brief(params.get("brief")),
            "trace_context": trace,
            "requires_independent_review": review,
        }
        for key in _EXECUTION_LISTS:
            if key in params:
                value = params[key]
                if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                    raise _invalid(f"{key} must be an array of non-empty strings")
                payload[key] = value
        return payload

    def watchdog_floor(self) -> float:
        # Leave the node enough time for its own bounded cancellation and receipt.
        return float(self.config.params.get("timeout", 1800)) + _RECONCILE_TIMEOUT + 1

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        context: dict[str, Any] = {}
        try:
            if not has_local_studio_access():
                raise _ExecutionError("denied", LOCAL_STUDIO_REQUIRED)
            payload = self._payload(inputs)
            context = {key: payload[key] for key in ("idempotency_key", "team", "task_id")}
            resumed = _studio_resume.get()
            prior = None if resumed is None else resumed.get(payload["stage_id"], {})
            if prior:
                context.update({key: prior[key] for key in (*context, "execution_id", "status_ref") if key in prior})
            timeout = float(self.config.params.get("timeout", 1800))
            poll_interval = float(self.config.params.get("poll_interval", _POLL_INTERVAL))
            if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(poll_interval):
                raise _invalid("timeout must be positive and timing values must be finite")
            poll_interval = max(0.05, min(30, poll_interval))
            key = os.environ.get("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "").strip()
            if not key:
                raise _ExecutionError("denied", "A dedicated Studio team execution API key is required")
            async with loopback_async_client(
                base_url=configured_studio_url(),
                headers={"x-api-key": key},
                timeout=10.0,
            ) as client:
                return await self._execute(client, payload, context, timeout, poll_interval, prior)
        except (ValueError, TypeError) as exc:
            return self._failure(_invalid("Invalid team execution parameters"), context, type(exc).__name__)
        except _ExecutionError as exc:
            return self._failure(exc, context)

    @staticmethod
    def _failure(error: _ExecutionError, context: dict[str, Any], error_type: str = "") -> NodeResult:
        logger.warning(
            "Studio team execution failed id=%s category=%s type=%s",
            context.get("execution_id"),
            error.category,
            error_type,
        )
        data = {**context, "failure_category": error.category}
        if error.category == "outcome_unknown":
            data.update(status="outcome_unknown", next_action="reconcile")
        return NodeResult(
            status=NodeStatus.FAILED, error=str(error), data=data, blocks_downstream=error.category == "outcome_unknown"
        )

    async def _execute(
        self,
        client: httpx.AsyncClient,
        payload: dict[str, Any],
        context: dict[str, Any],
        timeout: float,
        poll_interval: float,
        prior: dict[str, Any] | None,
    ) -> NodeResult:
        review_required = payload["requires_independent_review"] or bool(
            (prior or {}).get("requires_independent_review")
        )
        path = ""
        try:
            with interrupt_on_workflow_cancel():
                async with asyncio.timeout(timeout):
                    body = None if prior is None else await self._find(client, context, allow_missing=not prior)
                    if body is None:
                        try:
                            body = await _request(client, "POST", _BASE, json=payload)
                        except httpx.ConnectError as exc:
                            raise _ExecutionError("dependency_unavailable", "Could not connect to Studio") from exc
                        except (httpx.TransportError, _ExecutionError) as exc:
                            if isinstance(exc, _ExecutionError) and exc.category != "outcome_unknown":
                                raise
                            body = await self._find(client, context)
                    path = _reference(body, context.get("execution_id", ""))
                    context["execution_id"] = path.rsplit("/", 1)[1]
                    context["status_ref"] = path
                    while _status(body) in _ACTIVE:
                        body = await _request(client, "GET", path)
                        _reference(body, context["execution_id"])
                        if _status(body) in _ACTIVE:
                            await asyncio.sleep(poll_interval)
                    return await self._read_result(client, path, context, review_required, _status(body))
        except TimeoutError:
            return await self._cancel(client, path, context, review_required, poll_interval)
        except asyncio.CancelledError:
            return await self._cancel(client, path, context, review_required, poll_interval)
        except httpx.TransportError as exc:
            raise _unknown("Lost connection to Studio; reconcile the original execution") from exc
        except _ExecutionError as exc:
            if path and exc.category != "outcome_unknown":
                raise _unknown("Studio cannot confirm an accepted execution; reconcile the original execution") from exc
            raise

    @staticmethod
    async def _find(
        client: httpx.AsyncClient, context: dict[str, Any], *, allow_missing: bool = False
    ) -> dict[str, Any] | None:
        try:
            return await _request(
                client, "GET", f"{_BASE}/by-key", params={key: context[key] for key in ("team", "idempotency_key")}
            )
        except _ExecutionNotFound as exc:
            if allow_missing:
                return None
            raise _unknown("Studio did not confirm submission; reconcile by the original idempotency key") from exc
        except (httpx.TransportError, _ExecutionError) as exc:
            raise _unknown("Studio did not confirm submission; reconcile by the original idempotency key") from exc

    @staticmethod
    async def _read_result(
        client: httpx.AsyncClient,
        path: str,
        context: dict[str, Any],
        review_required: bool,
        status: str,
    ) -> NodeResult:
        body = await _request(client, "GET", f"{path}/result")
        _reference(body, context["execution_id"])
        actual = _status(body)
        if status != actual and not (status == "awaiting_review" and actual in {"completed", "failed"}):
            raise _unknown("Studio execution status and result disagree")
        return _outcome(body, context, review_required)

    async def _cancel(
        self,
        client: httpx.AsyncClient,
        path: str,
        context: dict[str, Any],
        review_required: bool,
        poll_interval: float,
    ) -> NodeResult:
        try:
            async with asyncio.timeout(_RECONCILE_TIMEOUT):
                if not path:
                    path = _reference(await self._find(client, context), context.get("execution_id", ""))
                    context.update(execution_id=path.rsplit("/", 1)[1], status_ref=path)
                body = await _request(client, "POST", f"{path}/cancel")
                _reference(body, context["execution_id"])
                while _status(body) in _ACTIVE:
                    body = await _request(client, "GET", path)
                    _reference(body, context["execution_id"])
                    if _status(body) in _ACTIVE:
                        await asyncio.sleep(min(poll_interval, 1.0))
                if _status(body) == "cancelled":
                    return _outcome(body, context, review_required)
                result = await self._read_result(client, path, context, review_required, _status(body))
                if result.status != NodeStatus.SUCCESS:
                    result.blocks_downstream = True
                return result
        except (TimeoutError, httpx.TransportError, _ExecutionError):
            return self._failure(
                _unknown("Studio did not confirm cancellation; reconcile the original execution"), context
            )
