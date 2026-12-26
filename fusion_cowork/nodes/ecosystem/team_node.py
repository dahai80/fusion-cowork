"""Fusion ecosystem interop node — drives agent-studio team members via teams.* RPC (issue #488).

Design boundary (fusion-team-architecture-2026-11-14.md §5.4): DAG orchestration
stays in cowork; the node handler is just "one team call" — invoking
agent-studio's teams.add_task / teams.run_member / teams.status (JSON-RPC 2.0,
POST /v1/rpc, same auth tier as subagent.*), without moving team logic into the
cowork engine. When T3 (agent-studio teams.* dispatcher) is not deployed the
node fails loudly with a hint — no silent degradation.

Mirror path (one-way DAG→task board): params/inputs.blocked_by pass through
teams.add_task; DAG artifact references attach to the task via artifact_refs
(artifact_channel ref, never full text).

Failure semantics: node failure does not write back to the task board — board
state is maintained by the kernel state machine, DAG failure does not pollute
team state; on timeout the task_id is kept for manual lookup (same detach
semantics as studio_run).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional

import httpx

from fusion_cowork._loopback_http import loopback_async_client

from ...engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    coerce_params,
    register_node,
)

logger = logging.getLogger(__name__)

# product-level call (roadmap §6): team_call drives agent-studio team members
# via teams.* JSON-RPC — the members/tasks live in the agent-studio daemon.
# In-process kernel TeamRuntime would change what executes (cowork-side
# subagents instead of studio members) — divergence documented in
# orchestrator/runner_pool.py (issue #494 Part B).
_DEFAULT_BASE_URL = "http://127.0.0.1:11442"

# Aligned with studio_run's terminal-state semantics (board done/failed are terminal)
_TASK_TERMINAL_STATUSES = frozenset({"done", "failed"})

_POLL_INTERVAL = 2.0
_POLL_INTERVAL_MIN = 0.05
_POLL_INTERVAL_MAX = 30.0

# T3 missing signature: JSON-RPC -32601 (deny-by-default allowlist does not include teams.*)
_METHOD_NOT_FOUND = -32601


def _get_base_url() -> str:
    return os.environ.get("FUSION_AGENT_STUDIO_URL", _DEFAULT_BASE_URL).rstrip("/")


def _build_headers() -> Dict[str, str]:
    # Upstream auth optional: trusted local passthrough when no key configured, x-api-key header when set (same as studio_node)
    key = os.environ.get("FUSION_AGENT_STUDIO_API_KEY", "").strip()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["x-api-key"] = key
    return headers


def _clamp_poll_interval(value: float) -> float:
    if value < _POLL_INTERVAL_MIN:
        return _POLL_INTERVAL_MIN
    if value > _POLL_INTERVAL_MAX:
        return _POLL_INTERVAL_MAX
    return value


async def _rpc_call(client: httpx.AsyncClient, method: str, params: Dict[str, Any]) -> Any:
    # agent-studio rpc_bridge: POST /v1/rpc, JSON-RPC 2.0 envelope, deny-by-default allowlist
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    resp = await client.post("/v1/rpc", json=payload)
    resp.raise_for_status()
    body = resp.json()
    if isinstance(body, dict) and body.get("error"):
        err = body["error"]
        code = err.get("code")
        message = str(err.get("message", ""))
        if code == _METHOD_NOT_FOUND:
            raise _TeamsMethodUnavailable(f"{method}: {message}")
        raise _TeamsRpcError(f"{method}: {message or code}")
    return (body or {}).get("result")


class _TeamsRpcError(Exception):
    pass


class _TeamsMethodUnavailable(Exception):
    pass


@register_node
class TeamCallNode(BaseNode):
    """Team call node — drives agent-studio team members to execute tasks from within a cowork DAG.

    run mode (default): teams.add_task creates the task → teams.run_member runs
    the member → polls teams.status until the task is terminal; add_task mode
    only writes the task board (DAG→board mirror); run_member mode runs an
    existing task_id without creating a new task.
    """

    name = "team_call"
    display_name = "团队调用"  # i18n: user-facing
    category = NodeCategory.FUSION_ECOSYSTEM
    description = (
        "Drive an agent-studio team member from a DAG node (teams.add_task / "
        "teams.run_member / teams.status over JSON-RPC); task completion "
        " awaited on the board, DAG failure never mutates team state"
    )
    icon = "👥"
    default_label = "团队调用"  # i18n: user-facing

    inputs = [
        # i18n: user-facing
        {"key": "team", "label": "团队名", "type": "string"},
        # i18n: user-facing
        {"key": "member", "label": "成员", "type": "string"},
        # i18n: user-facing
        {"key": "task_id", "label": "任务 ID", "type": "string"},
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
    ]

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                # i18n: user-facing
                "team": {"type": "string", "description": "团队名 (已 teams.register 的编制)"},
                # i18n: user-facing
                "member": {"type": "string", "description": "要驱动的成员名 (run/run_member 模式必填)"},
                "mode": {
                    "type": "string",
                    "enum": ["run", "add_task", "run_member"],
                    # i18n: user-facing
                    "description": (
                        "run = 建任务+跑成员+等终态 (缺省); add_task = 只在任务板建任务 "  # i18n: user-facing
                        "(DAG→板镜像); run_member = 跑既有 task_id 不建新任务"  # i18n: user-facing
                    ),
                    "default": "run",
                },
                # i18n: user-facing
                "task_id": {"type": "string", "description": "run_member 模式必填 — 既有任务 ID"},
                # i18n: user-facing
                "task_title": {"type": "string", "description": "run/add_task 模式的任务标题"},
                # i18n: user-facing
                "task_desc": {"type": "string", "description": "任务描述 (写入任务板)"},
                # i18n: user-facing
                "brief": {"type": "string", "description": "成员执行 brief (spawn_protocol 7 字段由上游补全)"},
                "blocked_by": {
                    "type": "array",
                    "items": {"type": "string"},
                    # i18n: user-facing
                    "description": "DAG→任务板镜像: 上游任务 ID 列表随 add_task 透传 (blocked_by)",
                },
                "artifact_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    # i18n: user-facing
                    "description": "挂到任务的工件引用列表 (artifact_channel ref, 不走全文)",
                },
                "timeout": {
                    "type": "number",
                    # i18n: user-facing
                    "description": "等待任务终态的总超时秒数 (缺省 1800)",
                    "default": 1800.0,
                },
                # i18n: user-facing
                "poll_interval": {"type": "number", "description": "状态轮询间隔秒数", "default": 2.0},
            },
            "required": ["team"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = self.config.params
        params = coerce_params(params or {}, self.get_params_schema())

        team = str(inputs.get("team", params.get("team", "")) or "").strip()
        member = str(inputs.get("member", params.get("member", "")) or "").strip()
        mode = str(params.get("mode") or "run").strip().lower()
        task_id = str(inputs.get("task_id", params.get("task_id", "")) or "").strip()
        task_title = str(params.get("task_title", "") or "")
        task_desc = str(params.get("task_desc", "") or "")
        brief = str(params.get("brief", "") or "")
        blocked_by = self._str_list(params.get("blocked_by")) or self._str_list(inputs.get("blocked_by"))
        artifact_refs = self._str_list(params.get("artifact_refs")) or self._str_list(inputs.get("artifact_refs"))
        # issue #827: dispatch trace context rides teams.add_task verbatim — non-dict values are ignored with a warning, never crash
        trace_context = params.get("trace_context")
        if trace_context is not None and not isinstance(trace_context, dict):
            logger.warning(
                "TeamCallNode trace_context must be an object, got %s — dropping", type(trace_context).__name__
            )
            trace_context = None
        timeout = float(params.get("timeout") or 1800.0)
        poll_interval = _clamp_poll_interval(float(params.get("poll_interval", _POLL_INTERVAL) or _POLL_INTERVAL))

        if not team:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="缺少必填参数 team",  # i18n: user-facing
                summary="参数不完整",  # i18n: user-facing
            )  # i18n: user-facing
        if mode in ("run", "run_member") and not member:
            # i18n: user-facing
            return NodeResult(status=NodeStatus.FAILED, error=f"mode={mode} 缺少必填参数 member", summary="参数不完整")
        if mode == "run_member" and not task_id:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="mode=run_member 缺少必填参数 task_id",  # i18n: user-facing
                summary="参数不完整",  # i18n: user-facing
            )
        if mode in ("run", "add_task") and not task_title:
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"mode={mode} 缺少必填参数 task_title",  # i18n: user-facing
                summary="参数不完整",  # i18n: user-facing
            )

        logger.info(
            "TeamCallNode start team=%r member=%r mode=%s timeout=%.0fs",
            team,
            member,
            mode,
            timeout,
        )
        try:
            async with loopback_async_client(
                base_url=_get_base_url(),
                headers=_build_headers(),
                timeout=60.0,
            ) as client:
                # Lifecycle guard: inactive teams (paused/disbanded) are rejected outright, zero board writes
                state = await self._team_state(client, team)
                if state and str(state).lower() not in ("active", "", "unknown"):
                    return NodeResult(
                        status=NodeStatus.FAILED,
                        # i18n: user-facing
                        error=f"团队 {team} 状态为 {state} (非活跃), 拒绝执行且未改动任务板",
                        # i18n: user-facing
                        summary="团队非活跃",
                    )

                if mode == "add_task":
                    created = await self._add_task(
                        client,
                        team,
                        task_title,
                        task_desc,
                        member,
                        blocked_by,
                        artifact_refs,
                        trace_context=trace_context,
                    )
                    new_id = str(created.get("task_id", "") or "")
                    logger.info("TeamCallNode add_task team=%r task_id=%s", team, new_id)
                    return NodeResult(
                        status=NodeStatus.SUCCESS,
                        data={
                            "task_id": new_id,
                            "status": str(created.get("status", "todo")),
                            "summary": "",
                            "artifact_ref": "",
                        },
                        # i18n: user-facing
                        summary=f"任务板已建任务 {new_id}",
                    )

                if mode == "run_member":
                    target_id = task_id
                else:
                    created = await self._add_task(
                        client,
                        team,
                        task_title,
                        task_desc,
                        member,
                        blocked_by,
                        artifact_refs,
                        trace_context=trace_context,
                    )
                    target_id = str(created.get("task_id", "") or "")
                    if not target_id:
                        return NodeResult(
                            status=NodeStatus.FAILED,
                            error=f"teams.add_task 未返回 task_id: {created}",  # i18n: user-facing
                            summary="建任务失败",  # i18n: user-facing
                        )

                await self._run_member(client, team, member, target_id, brief, artifact_refs)
                return await self._await_task(client, team, target_id, timeout, poll_interval)
        except _TeamsMethodUnavailable as e:
            logger.error("TeamCallNode teams.* dispatcher unavailable: %s", e)
            return NodeResult(
                status=NodeStatus.FAILED,
                error=(
                    f"{e} — teams.* dispatcher 未部署 (需 agent-studio T3 / 0.16.0), 任务板未被改动"  # i18n: user-facing
                ),  # i18n: user-facing
                summary="teams.* 不可用",  # i18n: user-facing
            )
        except _TeamsRpcError as e:
            logger.error("TeamCallNode teams RPC error: %s", e)
            return NodeResult(status=NodeStatus.FAILED, error=str(e), summary="teams RPC 错误")  # i18n: user-facing
        except httpx.HTTPStatusError as e:
            code = e.response.status_code if e.response is not None else "?"
            body = e.response.text[:200] if e.response is not None else ""
            logger.error("TeamCallNode HTTP %s: %s", code, body)
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"agent-studio HTTP {code}: {body}",
                summary="上游 HTTP 错误",  # i18n: user-facing
            )
        except Exception as e:
            logger.exception("TeamCallNode execution exception")
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"团队调用异常: {e}",  # i18n: user-facing
                summary="执行异常",  # i18n: user-facing
            )  # i18n: user-facing

    @staticmethod
    def _str_list(value: Any) -> List[str]:
        if not isinstance(value, list):
            return []
        return [str(v).strip() for v in value if str(v).strip()]

    async def _team_state(self, client: httpx.AsyncClient, team: str) -> str:
        try:
            status = await _rpc_call(client, "teams.status", {"team": team})
        except _TeamsMethodUnavailable:
            raise
        except _TeamsRpcError:
            # Business errors like team-not-found are left for later calls to report — only runtime state matters here
            return "unknown"
        if isinstance(status, dict):
            return str(status.get("state", "") or "")
        return "unknown"

    async def _add_task(
        self,
        client: httpx.AsyncClient,
        team: str,
        title: str,
        desc: str,
        member: str,
        blocked_by: List[str],
        artifact_refs: List[str],
        trace_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"team": team, "title": title}
        if desc:
            payload["description"] = desc
        if member:
            payload["assignee"] = member
        # One-way mirror: DAG dependencies → task board blocked_by (design doc §5.4)
        if blocked_by:
            payload["blocked_by"] = blocked_by
        if artifact_refs:
            payload["artifact_refs"] = artifact_refs
        # issue #827: dispatch trace context passthrough (work_item_id / dispatch_id / brain_mode)
        if trace_context:
            payload["trace_context"] = trace_context
        result = await _rpc_call(client, "teams.add_task", payload)
        return result if isinstance(result, dict) else {}

    async def _run_member(
        self,
        client: httpx.AsyncClient,
        team: str,
        member: str,
        task_id: str,
        brief: str,
        artifact_refs: List[str],
    ) -> None:
        payload: Dict[str, Any] = {"team": team, "member": member, "task_id": task_id}
        if brief:
            payload["brief"] = brief
        if artifact_refs:
            payload["artifact_refs"] = artifact_refs
        await _rpc_call(client, "teams.run_member", payload)
        logger.info("TeamCallNode run_member team=%r member=%r task=%s", team, member, task_id)

    async def _await_task(
        self,
        client: httpx.AsyncClient,
        team: str,
        task_id: str,
        timeout: float,
        poll_interval: float,
    ) -> NodeResult:
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            status = await _rpc_call(client, "teams.status", {"team": team})
            state = str((status or {}).get("state", "") or "")
            if state and state.lower() not in ("active", "unknown"):
                # Team went inactive mid-run (paused/disbanded) — keep the task, no write-back
                return NodeResult(
                    status=NodeStatus.FAILED,
                    # i18n: user-facing
                    error=f"团队 {team} 运行中转为 {state}, 任务 {task_id} 保留在任务板",
                    data={"task_id": task_id, "status": state, "summary": "", "artifact_ref": ""},
                    # i18n: user-facing
                    summary="团队非活跃",
                )
            tasks = (status or {}).get("tasks") if isinstance(status, dict) else None
            task = (tasks or {}).get(task_id) if isinstance(tasks, dict) else None
            task = task if isinstance(task, dict) else {}
            task_status = str(task.get("status", "") or "")
            if task_status in _TASK_TERMINAL_STATUSES:
                summary = str(task.get("summary", "") or task.get("result", "") or "")
                refs = self._str_list(task.get("artifact_refs"))
                artifact_ref = refs[0] if refs else str(task.get("artifact_ref", "") or "")
                if task_status == "done":
                    logger.info("TeamCallNode task %s done on team %r", task_id, team)
                    return NodeResult(
                        status=NodeStatus.SUCCESS,
                        data={
                            "task_id": task_id,
                            "status": task_status,
                            "summary": summary,
                            "artifact_ref": artifact_ref,
                        },
                        # i18n: user-facing
                        summary=f"任务 {task_id} 已完成 ({summary[:60]})" if summary else f"任务 {task_id} 已完成",
                    )
                logger.warning("TeamCallNode task %s failed on team %r", task_id, team)
                return NodeResult(
                    status=NodeStatus.FAILED,
                    error=f"任务 {task_id} 在任务板终态 failed: {summary or '无详情'}",  # i18n: user-facing
                    data={"task_id": task_id, "status": task_status, "summary": summary, "artifact_ref": artifact_ref},
                    summary="任务失败",  # i18n: user-facing
                )
            if time.monotonic() >= deadline:
                # Same detach semantics as studio_run: timeout does not cancel the task —
                # it stays on the board, retrievable/reclaimable via task_id
                logger.warning(
                    "TeamCallNode task %s terminal-state wait timed out (%.0fs), kept on the board", task_id, timeout
                )
                return NodeResult(
                    status=NodeStatus.FAILED,
                    # i18n: user-facing
                    error=(
                        f"等待任务 {task_id} 终态超时 ({timeout:.0f}s), 任务已保留在任务板 "  # i18n: user-facing
                        f"(team={team}), 可凭 task_id 查询/回收"  # i18n: user-facing
                    ),
                    data={
                        "task_id": task_id,
                        "status": task_status or "unknown",
                        "summary": "",
                        "artifact_ref": "",
                        "detached": True,
                    },
                    summary="等待任务终态超时 (任务保留)",  # i18n: user-facing
                )
            await asyncio.sleep(poll_interval)
