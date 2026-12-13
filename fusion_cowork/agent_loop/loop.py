"""Agent Loop core implementation - conversational autonomous decision loop.

Flow:
  user input -> LLM decides one step action (RUN_NODE/REPLY/ASK/DONE, or PLAN
  when the plan-first gate is on)
  -> on RUN_NODE, execute the NodeRegistry node and feed the observed result back into history
  -> keep deciding until DONE or user interruption
  -> a supplement message can be injected mid-run into the next decision round
  -> issue #774: plan-first gate (FUSION_COWORK_AGENT_PLAN=1) — RUN_NODE does
  not execute until the LLM produced a PLAN and the user approved it via
  continue_after_plan(); FUSION_COWORK_AGENT_AUTOPLAN=1 records the plan but
  does not pause. Absent env = old behavior (repo env-gate convention).

Degraded: LLM unavailable -> return a degraded-explanation turn, degraded=True, no node executed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── data structures ──


@dataclass
class AgentAction:
    type: str = "REPLY"
    node: str = ""
    params: Dict[str, Any] = field(default_factory=dict)
    message: str = ""
    steps: List[Dict[str, Any]] = field(default_factory=list)
    tasks: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class AgentTurn:
    role: str = "user"
    content: str = ""
    action: Optional[AgentAction] = None
    observation: str = ""


@dataclass
class AgentLoopResult:
    turns: List[AgentTurn] = field(default_factory=list)
    completed: bool = False
    interrupted: bool = False
    degraded: bool = False
    error: str = ""
    # issue #774: plan-first — set when the loop paused on an unapproved plan
    plan_pending: bool = False
    plan: List[Dict[str, Any]] = field(default_factory=list)


# ── AgentLoop ──


# i18n: user-facing
DEFAULT_SYSTEM_PROMPT = (
    "你是 Fusion-Cowork 桌面自动化助手。每轮必须决策一个动作并输出 JSON:\n"  # i18n: user-facing
    '{"type":"RUN_NODE","node":"节点名或中文别名","params":{...},"message":"说明"} '  # i18n: user-facing
    "执行一个节点; 或\n"  # i18n: user-facing
    '{"type":"REPLY","message":"回复用户"} 直接回复; 或\n'  # i18n: user-facing
    '{"type":"ASK","message":"向用户提问"} 需要用户补充信息; 或\n'  # i18n: user-facing
    '{"type":"SPAWN","tasks":[{"node":"节点名","params":{...},"label":"任务名"}],"message":"说明"} '  # i18n: user-facing
    "并行执行多个互不依赖的节点 (受并发上限约束); 或\n"  # i18n: user-facing
    '{"type":"USE_BROWSER","params":{"action":"navigate|click|fill|fill_form|snapshot|screenshot",...},"message":"说明"} '  # i18n: user-facing
    "执行一步浏览器操作 (变更动作后自动附带页面快照); 或\n"  # i18n: user-facing
    '{"type":"DONE","message":"任务完成总结"} 结束。\n'  # i18n: user-facing
    "重要: 任务完成时的最终总结必须用 DONE 输出, 不要用 REPLY (issue #784 — REPLY 结尾会让循环空转)。\n"  # i18n: user-facing
    "可用节点由系统注入。只输出 JSON, 不要多余文字。"  # i18n: user-facing
)

# issue #774: appended to the system prompt only when the plan-first gate is on
PLAN_PROMPT_SUFFIX = (
    "或者\n"  # i18n: user-facing
    '{"type":"PLAN","steps":[{"node":"节点名","params":{...},"why":"理由"}],"message":"计划说明"} '  # i18n: user-facing
    "输出覆盖任务全部步骤的完整执行计划。计划未经用户确认前不会执行任何节点。"  # i18n: user-facing
)

# issue #780: browser verb -> NodeRegistry node. The CDP nodes are the single
# browser implementation (fusion-browser via FUSION_BROWSER_CDP or external
# Chrome :9222); USE_BROWSER is convenience + auto-snapshot on top, not a new
# capability — RUN_NODE could already drive these nodes. cdp_* are
# HIGH_RISK_NODES; with the #774 plan gate on, browser steps are user-approved
# upfront via the plan card.
BROWSER_STEP_NODES: Dict[str, str] = {
    "navigate": "cdp_navigate",
    "snapshot": "cdp_snapshot",
    "click": "cdp_click",
    "fill": "cdp_fill",
    "fill_form": "cdp_fill_form",
    "screenshot": "cdp_screenshot",
}
# mutating steps get a fresh page snapshot appended to the observation
BROWSER_MUTATING_STEPS = frozenset({"navigate", "click", "fill", "fill_form"})


class AgentLoop:
    def __init__(
        self,
        mlx_client: Any = None,
        model: str = "",
        max_steps: int = 20,
        system_prompt: str = "",
        on_turn: Optional[Callable[[AgentTurn], None]] = None,
        plan_mode: Optional[bool] = None,
    ):
        self._client = mlx_client
        if self._client is None:
            from ..ai.mlx_client import FusionMLXClient

            self._client = FusionMLXClient()
        self._model = model
        self._max_steps = max_steps
        self._system_prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
        # issue #774: plan-first gate — constructor override > env; env absent = old behavior
        self._plan_enabled = (
            plan_mode if plan_mode is not None else os.environ.get("FUSION_COWORK_AGENT_PLAN", "") == "1"
        )
        self._auto_plan = os.environ.get("FUSION_COWORK_AGENT_AUTOPLAN", "") == "1"
        # issue #778: cross-run memory — opt-in FUSION_COWORK_AGENT_MEMORY=1;
        # the bridge itself additionally requires FUSION_MEMORY_API_KEY
        # (from_env -> None = integration off). Retrieval injects a system
        # message at run start, the interaction commits at DONE. All memory
        # paths degrade silently (warn + continue) — never break the loop.
        self._memory_enabled = os.environ.get("FUSION_COWORK_AGENT_MEMORY", "") == "1"
        if self._plan_enabled:
            self._system_prompt = self._system_prompt + "\n" + PLAN_PROMPT_SUFFIX
        # plan state machine: none (gate off) -> pending -> approved
        self._plan_state = "none"
        self._plan: List[Dict[str, Any]] = []
        self._plan_nudges = 0
        self._resolved_model = ""
        # issue #784: last decision-failure hint (JSONDecodeError → likely
        # gateway allowlist/auth text body) + repeated-REPLY spin guard state
        self._decision_error = ""
        self._last_reply: str = ""
        self._on_turn = on_turn
        self._messages: List[Dict[str, str]] = [{"role": "system", "content": self._system_prompt}]
        self._interrupted = False
        # R-2: in-flight node.execute handle so interrupt() can truly cancel (old version only flipped a flag, node kept running)
        self._exec_handle: Optional[asyncio.Task] = None
        # R-2: single-node execution timeout (seconds), 0=unlimited; default 60s prevents shell/REPL from stalling the whole loop
        self._node_timeout: float = 60.0
        self._supplement_queue: asyncio.Queue[str] = asyncio.Queue()
        self._available_nodes = self._collect_node_catalog()
        logger.debug(f"AgentLoop initialized, {len(self._available_nodes)} available nodes")

    def _collect_node_catalog(self) -> str:
        try:
            from ..engine.node import NodeRegistry

            nodes = NodeRegistry.list()
            lines = []
            for n in nodes:
                params = n.get("params_schema", {}).get("properties", {})
                pstr = ", ".join(params.keys()) if params else "无"  # i18n: user-facing
                lines.append(f"- {n['name']} (别名可解析): {n['description']} [参数: {pstr}]")  # i18n: user-facing
            return "\n".join(lines) or "(无已注册节点)"  # i18n: user-facing
        except Exception as e:
            logger.warning(f"node catalog collection failed: {e}")
            # i18n: user-facing
            return "(节点目录不可用)"  # i18n: user-facing

    async def run(self, user_input: str) -> AgentLoopResult:
        result = AgentLoopResult()
        # R-1: reset history to system prompt only at run start, preventing unbounded cross-run accumulation (old version never cleared)
        self._messages = [{"role": "system", "content": self._system_prompt}]
        self._interrupted = False
        self._exec_handle = None
        # issue #774: fresh plan state per run; gate on = waiting for the first PLAN
        self._plan_state = "pending" if self._plan_enabled else "none"
        self._plan = []
        self._plan_nudges = 0
        # issue #784: per-run spin guard + decision-error hint reset
        self._last_reply = ""
        self._decision_error = ""
        self._messages.append({"role": "user", "content": user_input})
        result.turns.append(AgentTurn(role="user", content=user_input))

        # issue #778: recall relevant long-term memories into the run context
        if self._memory_enabled:
            await self._inject_memory(user_input)

        self._resolved_model = await self._resolve_model()
        logger.info(f"AgentLoop start, model={self._resolved_model}, max_steps={self._max_steps}")
        await self._run_loop(result)
        return result

    async def continue_after_plan(
        self, approved: bool = True, steps: Optional[List[Dict[str, Any]]] = None
    ) -> AgentLoopResult:
        # issue #774: resume after the plan card — approved starts execution
        # (optionally with user-modified steps), rejected sends the loop back
        # to planning. Caller accumulates turns from both results.
        result = AgentLoopResult()
        if not approved:
            self._plan_state = "pending"
            self._plan = []
            self._plan_nudges = 0
            self._messages.append(
                {
                    "role": "user",
                    "content": "[计划否决] 用户否决了计划, 请重新规划或用 ASK 向用户确认需求。",
                }  # i18n: user-facing
            )
            result.turns.append(AgentTurn(role="user", content="[计划否决]"))  # i18n: user-facing
            logger.info("plan rejected — loop returned to planning")
        else:
            self._plan_state = "approved"
            if steps:
                self._plan = steps
                self._messages.append(
                    {
                        "role": "user",
                        "content": f"[计划确认] 按用户修改后的计划执行: {json.dumps(steps, ensure_ascii=False)}",  # i18n: user-facing
                    }
                )
                logger.info(f"plan approved with modifications: {len(steps)} steps")
            else:
                self._messages.append(
                    {"role": "user", "content": "[计划确认] 计划已确认, 开始执行。"}
                )  # i18n: user-facing
                logger.info(f"plan approved: {len(self._plan)} steps")
            result.turns.append(AgentTurn(role="user", content="[计划确认]"))  # i18n: user-facing
        await self._run_loop(result)
        return result

    async def _run_loop(self, result: AgentLoopResult) -> None:
        for step in range(self._max_steps):
            if self._interrupted:
                result.interrupted = True
                logger.info("AgentLoop interrupted by user")
                break

            supplement = await self._drain_supplement()
            if supplement:
                # i18n: user-facing
                self._messages.append({"role": "user", "content": f"[用户补充] {supplement}"})  # i18n: user-facing
                # i18n: user-facing
                result.turns.append(AgentTurn(role="user", content=f"[补充] {supplement}"))  # i18n: user-facing
                logger.info(f"user supplement injected: {supplement[:60]}")

            action = await self._decide(self._resolved_model)
            if action is None:
                result.degraded = True
                result.error = f"LLM 决策失败 (降级): {self._decision_error}".rstrip(": ")  # i18n: user-facing
                result.turns.append(
                    AgentTurn(role="assistant", content="决策失败, LLM 不可用, 进入降级模式。")  # i18n: user-facing
                )
                break

            # issue #774: PLAN — record the plan; pause for approval unless
            # auto-plan. An empty/invalid plan degrades to REPLY.
            if action.type == "PLAN":
                if not action.steps:
                    logger.warning("PLAN with empty steps — degrading to REPLY")
                    continue
                self._plan = action.steps
                result.plan = action.steps
                turn = AgentTurn(role="assistant", content=action.message, action=action)
                result.turns.append(turn)
                self._messages.append(
                    {"role": "assistant", "content": json.dumps(_action_to_dict(action), ensure_ascii=False)}
                )
                if self._plan_state == "approved":
                    # replan after approval — updated plan, keep executing
                    logger.info(f"plan updated post-approval: {len(self._plan)} steps")
                    continue
                if self._auto_plan:
                    self._plan_state = "approved"
                    logger.info("auto-plan enabled — plan recorded, continuing without pause")
                    continue
                self._plan_state = "pending"
                result.plan_pending = True
                logger.info(f"plan pending approval: {len(self._plan)} steps")
                break

            # issue #774/#777: gate — no execution (node or spawn) before an
            # approved plan; nudge the LLM toward producing one, degrade-open
            # after 2 refusals so a stubborn model cannot deadlock the loop
            if action.type in ("RUN_NODE", "SPAWN", "USE_BROWSER") and self._plan_state not in ("none", "approved"):
                self._plan_nudges += 1
                if self._plan_nudges <= 2:
                    logger.info(f"{action.type} before approved plan — nudging for PLAN")
                    self._messages.append(
                        {
                            "role": "system",
                            "content": "[计划模式] 请先输出完整执行计划 (type=PLAN), 用户确认后才会执行。",
                        }  # i18n: user-facing
                    )
                    continue
                logger.warning("no PLAN produced after 2 nudges — degrading to direct execution")
                self._plan_state = "approved"

            turn = AgentTurn(role="assistant", content=action.message, action=action)
            result.turns.append(turn)
            self._messages.append(
                {"role": "assistant", "content": json.dumps(_action_to_dict(action), ensure_ascii=False)}
            )

            if action.type == "DONE":
                result.completed = True
                # issue #778: write the interaction back to fusion-memory
                if self._memory_enabled:
                    await self._commit_memory(result)
                logger.info(f"AgentLoop completed (step {step}): {action.message[:80]}")
                break
            if action.type in ("REPLY", "ASK"):
                if self._on_turn:
                    self._on_turn(turn)
                if action.type == "ASK":
                    break
                # issue #784: models often end with REPLY instead of DONE —
                # an identical consecutive REPLY is a spin signal, close the
                # run as completed instead of burning the remaining steps
                if action.message and action.message == self._last_reply:
                    result.completed = True
                    if self._memory_enabled:
                        await self._commit_memory(result)
                    logger.info(f"repeated identical REPLY treated as DONE (step {step})")
                    break
                self._last_reply = action.message
                continue

            if action.type == "RUN_NODE":
                observation = await self._execute_node(action)
                turn.observation = observation
                # i18n: user-facing
                self._messages.append({"role": "system", "content": f"[节点观察] {observation}"})  # i18n: user-facing
                if self._on_turn:
                    self._on_turn(turn)
            elif action.type == "SPAWN":
                # issue #777: parallel independent node tasks — each result is
                # fed back as a labeled observation; empty tasks degrade to REPLY
                if not action.tasks:
                    logger.warning("SPAWN with empty tasks — degrading to REPLY")
                    continue
                observation = await self._spawn_tasks(action)
                turn.observation = observation
                # i18n: user-facing
                self._messages.append({"role": "system", "content": f"[并行观察] {observation}"})  # i18n: user-facing
                if self._on_turn:
                    self._on_turn(turn)
            elif action.type == "USE_BROWSER":
                # issue #780: one browser step via the CDP nodes; mutating
                # steps auto-attach a fresh page snapshot so the model sees
                # the post-action state (snapshot→act loop). Gated by the
                # plan-first gate like every other execution action.
                observation = await self._execute_browser_step(action)
                turn.observation = observation
                # i18n: user-facing
                self._messages.append({"role": "system", "content": f"[浏览器观察] {observation}"})  # i18n: user-facing
                if self._on_turn:
                    self._on_turn(turn)
            else:
                logger.warning(f"unknown action type: {action.type}, treating as REPLY")
                continue
        else:
            logger.warning(f"AgentLoop reached max_steps={self._max_steps}, stopping")
            result.turns.append(
                AgentTurn(role="assistant", content=f"达到最大步数 {self._max_steps}, 循环停止。")  # i18n: user-facing
            )

    async def _resolve_model(self) -> str:
        if self._model:
            return self._model
        try:
            models = await self._client.list_models()
            if models:
                mid = models[0].get("id", models[0].get("model", ""))
                if mid:
                    return mid
        except Exception as e:
            logger.debug(f"list_models failed: {e}")
        return "qwen3.5-9b"

    async def _decide(self, model: str) -> Optional[AgentAction]:
        prompt_messages = list(self._messages)
        if not any("[可用节点]" in m["content"] for m in prompt_messages if m["role"] == "system"):  # i18n: user-facing
            prompt_messages.append(
                {"role": "system", "content": f"[可用节点]\n{self._available_nodes}"}  # i18n: user-facing
            )
        try:
            resp = await self._client.chat(model, prompt_messages, temperature=0.3, max_tokens=1024)
            return _parse_action(resp.content.strip())
        except Exception as e:
            # issue #784: gateways may answer 2xx with a plain-text error body
            # (model allowlist / auth text) — surface the likely cause instead
            # of a bare JSONDecodeError
            if isinstance(e, json.JSONDecodeError):
                self._decision_error = (
                    "上游返回了非 JSON 响应 (常见原因: 模型不在网关 allowlist 或鉴权文本错误, "
                    "检查模型名与 FUSION_CLIENT_KEY)"  # i18n: user-facing
                )
            else:
                self._decision_error = str(e)
            logger.warning(f"LLM decision call failed: {e}")
            return None

    async def _execute_node(self, action: AgentAction) -> str:
        try:
            from ..engine.node import NodeConfig, NodeRegistry

            backend = NodeRegistry.resolve_alias(action.node)
            node = NodeRegistry.create(backend, config=NodeConfig(params=action.params))
            if node is None:
                # i18n: user-facing
                return f"节点 '{action.node}' (→{backend}) 不存在"  # i18n: user-facing
            logger.info(f"executing node {backend}, params={action.params}")
            # R-2: node.execute has no timeout -> stalled loop; store the handle so interrupt can truly cancel
            self._exec_handle = asyncio.ensure_future(node.execute({}))
            try:
                r = await asyncio.wait_for(asyncio.shield(self._exec_handle), timeout=self._node_timeout)
            finally:
                self._exec_handle = None
            obs = {
                "status": r.status.value if r.status else "unknown",
                "summary": r.summary or "",
                "error": r.error or "",
                # i18n: user-facing
                "data": (r.data or {}) if len(str(r.data or {})) < 2000 else "(数据过大已省略)",  # i18n: user-facing
            }
            return json.dumps(obs, ensure_ascii=False)
        except TimeoutError:
            logger.warning(f"node execution timed out {action.node} ({self._node_timeout}s)")
            # i18n: user-facing
            return f"节点执行超时: {action.node}"  # i18n: user-facing
        except asyncio.CancelledError:
            logger.info(f"node execution interrupted: {action.node}")
            raise
        except Exception as e:
            logger.error(f"node execution failed {action.node}: {e}", exc_info=True)
            # i18n: user-facing
            return f"节点执行异常: {e}"  # i18n: user-facing

    async def _inject_memory(self, user_input: str) -> None:
        # issue #778: run-start recall — top-k memory blocks as a system
        # message; bridge None (no API key) or any failure degrades silently
        try:
            from ..memory_bridge import MemoryBridge

            bridge = MemoryBridge.from_env()
            if bridge is None:
                return
            context = await bridge.retrieve_context(user_input, top_k=3, token_budget=1024)
            if context:
                self._messages.append({"role": "system", "content": f"[记忆参考] {context}"})  # i18n: user-facing
                logger.info("agent-loop memory context injected")
        except Exception as e:
            logger.warning(f"agent-loop memory injection failed (degrading): {e}")

    async def _commit_memory(self, result: AgentLoopResult) -> None:
        # issue #778: run-end write-back — turns map onto the fm-core
        # Interaction contract via build_interaction (execution-style shims)
        try:
            from types import SimpleNamespace

            from ..memory_bridge import MemoryBridge

            bridge = MemoryBridge.from_env()
            if bridge is None:
                return
            steps = []
            for t in result.turns:
                if t.action and t.action.type in ("RUN_NODE", "SPAWN", "USE_BROWSER"):
                    if t.action.type == "SPAWN":
                        label = f"spawn({len(t.action.tasks)} tasks)"
                    elif t.action.type == "USE_BROWSER":
                        label = f"browser:{t.action.params.get('action', '')}"
                    else:
                        label = t.action.node
                    steps.append(
                        SimpleNamespace(
                            node_display_name="",
                            node_name=label,
                            status="success",
                            summary=(t.observation or "")[:200],
                        )
                    )
            interaction = MemoryBridge.build_interaction(
                session_id=f"agent_loop_{id(self)}",
                workflow_id="agent_loop",
                workflow_name="Agent Loop",
                description=next((t.content for t in result.turns if t.role == "user"), "")[:500],
                steps=steps,
                result_summary=result.turns[-1].content[:500] if result.turns else "",
            )
            await bridge.write_back(interaction)
            logger.info("agent-loop memory interaction committed")
        except Exception as e:
            logger.warning(f"agent-loop memory commit failed (degrading): {e}")

    def _spawn_concurrency_cap(self) -> int:
        # issue #777: hard cap on parallel node tasks (default 4); SPAWN count
        # above the cap runs in waves through the semaphore
        try:
            cap = int(os.environ.get("FUSION_COWORK_AGENT_SPAWN_CAP", "4"))
        except ValueError:
            cap = 4
        return max(1, cap)

    async def _spawn_tasks(self, action: AgentAction) -> str:
        # issue #777: run the SPAWN tasks concurrently (semaphore-capped);
        # one task's failure must not sink the others (gather isolation),
        # mirroring the per-task observation contract of RUN_NODE
        cap = self._spawn_concurrency_cap()
        semaphore = asyncio.Semaphore(cap)
        logger.info(f"SPAWN {len(action.tasks)} tasks, cap={cap}")

        async def run_one(index: int, task: Dict[str, Any]) -> Dict[str, Any]:
            node = str(task.get("node", ""))
            label = str(task.get("label") or node)
            params = task.get("params")
            if not isinstance(params, dict):
                params = {}
            async with semaphore:
                sub = AgentAction(type="RUN_NODE", node=node, params=params)
                observation = await self._execute_node(sub)
            return {"index": index, "label": label, "node": node, "observation": observation}

        results = await asyncio.gather(
            *(run_one(i, t) for i, t in enumerate(action.tasks) if isinstance(t, dict)),
            return_exceptions=True,
        )
        out: List[Dict[str, Any]] = []
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                out.append({"index": i, "error": str(r)})
            else:
                out.append(r)
        return json.dumps({"tasks": out, "cap": cap}, ensure_ascii=False)

    async def _execute_browser_step(self, action: AgentAction) -> str:
        # issue #780: execute one browser verb against the mapped CDP node;
        # mutating steps append the fresh a11y-tree snapshot as "page_state"
        # so the model can decide the next step from post-action reality
        params = action.params or {}
        verb = str(params.get("action", "")).lower()
        node_name = BROWSER_STEP_NODES.get(verb)
        if not node_name:
            available = ", ".join(sorted(BROWSER_STEP_NODES))
            logger.warning(f"unknown browser action: {verb}")
            return json.dumps({"error": f"未知浏览器动作: {verb} (可用: {available})"}, ensure_ascii=False)
        try:
            from ..engine.node import NodeRegistry

            if NodeRegistry.get(NodeRegistry.resolve_alias(node_name)) is None:
                raise LookupError(node_name)
        except Exception:
            return json.dumps({"error": f"浏览器节点未注册: {node_name} (CDP 环境不可用?)"}, ensure_ascii=False)
        sub = AgentAction(type="RUN_NODE", node=node_name, params={k: v for k, v in params.items() if k != "action"})
        observation = await self._execute_node(sub)
        if verb not in BROWSER_MUTATING_STEPS:
            return observation
        try:
            obs_data = json.loads(observation)
        except json.JSONDecodeError:
            return observation
        if obs_data.get("status") != "success":
            return observation
        try:
            snap = await self._execute_node(
                AgentAction(type="RUN_NODE", node=BROWSER_STEP_NODES["snapshot"], params={})
            )
            snap_data = json.loads(snap)
        except Exception as e:
            logger.debug(f"auto-snapshot after browser step failed: {e}")
            return observation
        obs_data["page_state"] = snap_data
        return json.dumps(obs_data, ensure_ascii=False)

    async def _drain_supplement(self) -> str:
        try:
            return await asyncio.wait_for(self._supplement_queue.get(), timeout=0.01)
        except TimeoutError:
            return ""
        except Exception:
            return ""

    def interrupt(self) -> None:
        self._interrupted = True
        # R-2: truly cancel the in-flight node.execute coroutine (old version only flipped a flag, current node ran to completion, user interruption had no effect)
        if self._exec_handle and not self._exec_handle.done():
            self._exec_handle.cancel()
            logger.info(f"cancelled in-flight node execution: handle={id(self._exec_handle)}")
        logger.info("interrupt signal received")

    async def supplement(self, message: str) -> None:
        await self._supplement_queue.put(message)
        logger.info(f"supplement message queued: {message[:60]}")


async def run_agent_loop(
    user_input: str,
    *,
    model: str = "",
    mlx_client: Any = None,
    max_steps: int = 20,
) -> AgentLoopResult:
    loop = AgentLoop(mlx_client=mlx_client, model=model, max_steps=max_steps)
    return await loop.run(user_input)


def _action_to_dict(action: AgentAction) -> Dict[str, Any]:
    return {
        "type": action.type,
        "node": action.node,
        "params": action.params,
        "message": action.message,
        "steps": action.steps,
        "tasks": action.tasks,
    }


def _parse_action(raw: str) -> Optional[AgentAction]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            logger.warning(f"cannot parse action JSON: {raw[:120]}")
            return AgentAction(type="REPLY", message=raw.strip()[:500])
        try:
            data = json.loads(match.group())
        except json.JSONDecodeError:
            logger.warning(f"action JSON extraction failed: {raw[:120]}")
            return AgentAction(type="REPLY", message=raw.strip()[:500])
    if not isinstance(data, dict):
        return AgentAction(type="REPLY", message=str(raw)[:500])
    atype = str(data.get("type", "REPLY")).upper()
    if atype not in ("RUN_NODE", "REPLY", "ASK", "DONE", "PLAN", "SPAWN", "USE_BROWSER"):
        atype = "REPLY"
    params = data.get("params", {})
    if not isinstance(params, dict):
        params = {}
    steps = data.get("steps", [])
    if not isinstance(steps, list):
        steps = []
    steps = [s for s in steps if isinstance(s, dict)]
    tasks = data.get("tasks", [])
    if not isinstance(tasks, list):
        tasks = []
    tasks = [t for t in tasks if isinstance(t, dict)]
    return AgentAction(
        type=atype,
        node=str(data.get("node", "")),
        params=params,
        message=str(data.get("message", "")),
        steps=steps,
        tasks=tasks,
    )
