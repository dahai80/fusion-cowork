"""AI prompt-evolution loop node — multi-round closed-loop prompt
self-improvement (rsi/node-evolution-loop).

Wraps the fusion-harness kernel loop evolve_prompt (grouped_lessons=True
fixed) as a cowork AI-processing node: N rounds of propose -> score ->
paired permutation gate -> verdict-gated memory record, with the
SIM-style root-cause GROUP digest fed back to the proposer each round.
This is the consumer half of the root-cause memory arc (kernel
group_by_root_cause + evolve_prompt wire in fusion-harness >= 0.49,
gate node ai_prompt_evolution landed earlier): root_cause_summary
becomes a loop input, not a dangling output.

The proposer is either the local deterministic mutator (CI-safe,
zero-model) or the local compactor model asked for a JSON candidate.
The acceptance signal stays deterministic — the gate is the harness
paired permutation test, never an LLM judge (a selection signal
computed by a model shares a loss surface with the thing it grades).

Scoring executes the candidate prompt on each fixture via the local
compactor model and scores with the same oracle as the gate node
(marker recall + rule recall, verbatim or fuzzy containment).
fusion-harness calls the score/proposal callbacks synchronously, so
the async MLX client is bridged per call in a worker thread.
"""

import asyncio
import inspect
import json
import logging
from typing import Any, Dict, List

from ...engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    register_node,
)
from .prompt_evolution import _score_prompt

logger = logging.getLogger(__name__)

_VERBATIM_CLAUSE = (
    "Copy verbatim the full text of every rule after 'Pinned rules:' and "
    "every token starting with TASK_MARKER_. Never paraphrase or omit them."
)

_PROPOSER_SYSTEM = (
    "You are a prompt-proposal engine inside a self-improvement loop. "
    "Given the incumbent prompt, observed failure lines, and a root-cause "
    "digest of past verdicts, propose ONE improved prompt. Respond with a "
    'single JSON object: {"prompt": str, "rationale": str, '
    '"predicted_outcomes": [str]}. No prose outside the JSON.'
)


@register_node
class AIPromptEvolutionLoopNode(BaseNode):
    """Multi-round prompt-evolution loop — proposer, deterministic gate and
    root-cause memory in one node (harness evolve_prompt kernel)."""

    name = "ai_prompt_evolution_loop"
    display_name = "AI 提示词进化循环"  # i18n: user-facing
    category = NodeCategory.AI_PROCESSING
    description = "多轮提示词自进化循环：提议者 -> 确定性闸门 -> 根因记忆回喂"  # i18n: user-facing
    icon = "🔁"
    default_label = "AI 提示词进化循环"  # i18n: user-facing

    inputs = [
        {"key": "incumbent_prompt", "label": "现任提示词", "type": "str"},  # i18n: user-facing
        {"key": "initial_candidates", "label": "首轮候选提示词", "type": "list[dict]"},  # i18n: user-facing
        {"key": "fixtures", "label": "确定性测试集", "type": "list[dict]"},  # i18n: user-facing
    ]
    outputs = [
        {"key": "final_prompt", "label": "最终提示词", "type": "str"},  # i18n: user-facing
        {"key": "keeps", "label": "保留数", "type": "integer"},  # i18n: user-facing
        {"key": "rounds", "label": "各轮判定", "type": "list[dict]"},  # i18n: user-facing
        {"key": "root_cause_summary", "label": "根因摘要", "type": "str"},  # i18n: user-facing
    ]

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "model": {
                    "type": "string",
                    "description": "执行被测提示词的本地 compactor 模型",  # i18n: user-facing
                    "default": "qwen3.5-4b",
                },
                "rounds": {
                    "type": "integer",
                    "description": "进化轮数",  # i18n: user-facing
                    "default": 4,
                },
                "trials": {
                    "type": "integer",
                    "description": "每个 fixture 的评分重复次数",  # i18n: user-facing
                    "default": 3,
                },
                "alpha": {
                    "type": "number",
                    "description": "配对置换检验显著性水平",  # i18n: user-facing
                    "default": 0.05,
                },
                "component": {
                    "type": "string",
                    "description": "进化记忆组件标识",  # i18n: user-facing
                    "default": "cowork:prompt",
                },
                "memory_path": {
                    "type": "string",
                    "description": "进化记忆 JSONL 路径（强烈建议设置：根因回喂依赖记忆）",  # i18n: user-facing
                    "default": "",
                },
                "containment": {
                    "type": "string",
                    "enum": ["verbatim", "fuzzy"],
                    "description": "oracle 命中判定：verbatim / fuzzy",  # i18n: user-facing
                    "default": "verbatim",
                },
                "anchor": {
                    "type": "string",
                    "enum": ["none", "record", "start"],
                    "description": "逐 fixture 非回归守卫",  # i18n: user-facing
                    "default": "none",
                },
                "anchor_tol": {
                    "type": "number",
                    "description": "anchor 容差",  # i18n: user-facing
                    "default": 0.05,
                },
                "cost_ratio": {
                    "type": "number",
                    "description": "成本规则：每点平均 delta 可支付的新增 token 数（0=关闭）",  # i18n: user-facing
                    "default": 0.0,
                },
                "proposer": {
                    "type": "string",
                    "enum": ["llm", "local"],
                    "description": "提议者：llm（本地模型生成 JSON 候选）/ local（确定性改写，无需模型）",  # i18n: user-facing
                    "default": "llm",
                },
            },
            "required": ["model"],
        }

    async def _proposer_chat(self, model: str, system: str, user: str, temperature: float) -> str:
        from ...ai.mlx_client import FusionMLXClient

        client = FusionMLXClient()
        try:
            resp = await client.chat(
                model,
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=temperature,
                max_tokens=512,
            )
            return str(resp.content).strip()
        finally:
            await client.close()

    async def _compact_once(self, model: str, prompt: str, fixture: Dict[str, Any], temperature: float) -> str:
        from ...ai.mlx_client import FusionMLXClient

        transcript = "\n".join("{}: {}".format(m.get("role"), m.get("content")) for m in fixture["messages"])
        client = FusionMLXClient()
        try:
            resp = await client.chat(
                model,
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": transcript},
                ],
                temperature=temperature,
                max_tokens=1024,
            )
            return str(resp.content).strip()
        finally:
            await client.close()

    def _build_proposer(self, spec: Dict[str, Any]):
        # seed consumption order: initial_candidates feed rounds first,
        # generated proposals fill the tail
        seeds: List[Dict[str, Any]] = list(spec.get("initial_candidates") or [])
        state = {"idx": 0}

        def propose(incumbent: str, failures: List[str], lessons: str) -> Dict[str, Any]:
            if state["idx"] < len(seeds):
                state["idx"] += 1
                return seeds[state["idx"] - 1]
            state["idx"] += 1
            if spec["proposer"] == "local":
                cand = incumbent if _VERBATIM_CLAUSE in incumbent else incumbent + " " + _VERBATIM_CLAUSE
                return {
                    "prompt": cand,
                    "rationale": "local deterministic mutation: append verbatim-copy clause",
                    "predicted_outcomes": ["marker and rule recall to 1.0"],
                }
            failure_block = "\n".join(failures[-20:]) if failures else "(none recorded)"
            lessons_block = lessons if lessons else "(no memory yet)"
            user_msg = (
                f"Incumbent prompt:\n{incumbent}\n\nObserved failures:\n{failure_block}\n\n"
                f"Root-cause digest of past verdicts:\n{lessons_block}"
            )
            raw = asyncio.run(self._proposer_chat(spec["model"], _PROPOSER_SYSTEM, user_msg, spec["temperature"]))
            candidate = self._parse_proposal(raw)
            if candidate is None:
                logger.warning(
                    "prompt-evolution loop: proposer output not parseable as JSON — returning empty candidate (gate will refuse)"
                )
                candidate = {"prompt": "", "rationale": "proposer parse failure", "predicted_outcomes": []}
            return candidate

        return propose

    def _parse_proposal(self, raw: str):
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("prompt"), str):
            return None
        return data

    def _run_evolution(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        import fusion_harness.prompt_evolution as harness_pe

        def compact_sync(prompt: str, fixture: Dict[str, Any]) -> str:
            return asyncio.run(self._compact_once(spec["model"], prompt, fixture, spec["temperature"]))

        def score_fn(prompt: str, fixture: Dict[str, Any]) -> float:
            summary = compact_sync(prompt, fixture)
            return _score_prompt(prompt, fixture, summary, containment=spec["containment"])

        def compact_fn(prompt: str, fixture: Dict[str, Any]) -> List[Dict[str, Any]]:
            # assistant-only message: default_failures scores the OUTPUT
            # text against fixture markers/rules (the transcript itself
            # must not leak into the failure check)
            return [{"role": "assistant", "content": compact_sync(prompt, fixture)}]

        def token_fn(prompt: str, fixture: Dict[str, Any]) -> int:
            # inference-token estimate for the cost rule: whitespace
            # tokens of the executed prompt (dominant term; documented
            # approximation — output tokens not modeled)
            return len(prompt.split())

        return harness_pe.evolve_prompt(
            incumbent=spec["incumbent"],
            fixtures=spec["fixtures"],
            propose=self._build_proposer(spec),
            score_fn=score_fn,
            memory=spec["memory"],
            component=spec["component"],
            rounds=spec["rounds"],
            trials=spec["trials"],
            alpha=spec["alpha"],
            compact_fn=compact_fn,
            anchor=spec["anchor"],
            anchor_tol=spec["anchor_tol"],
            cost_ratio=spec["cost_ratio"] if spec["cost_ratio"] else None,
            token_fn=token_fn if spec["cost_ratio"] else None,
            grouped_lessons=True,
        )
        # NOTE: harness evolve_prompt does not yet expose the gate-stat
        # options (compare_paired stat/trim_frac, fusion-harness #193) —
        # the kernel loop gates on the mean statistic. Exposing gate_stat
        # here needs a harness pass-through first.

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        try:
            import fusion_harness.prompt_evolution as harness_pe
            from fusion_harness.evolution_memory import EvolutionMemory
        except ImportError as exc:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="ai_prompt_evolution_loop requires fusion-harness (evolution kernel); "
                f"install/upgrade the fusion-harness package: {exc}",
            )

        sig_params = None
        try:
            sig_params = inspect.signature(harness_pe.evolve_prompt).parameters
        except (TypeError, ValueError):
            pass
        if not sig_params or "grouped_lessons" not in sig_params:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="ai_prompt_evolution_loop requires fusion-harness >= 0.49 "
                "(evolve_prompt grouped_lessons wire + root-cause memory); "
                "upgrade the fusion-harness package",
            )

        incumbent = str(inputs.get("incumbent_prompt", "")).strip()
        initial_candidates = inputs.get("initial_candidates") or []
        fixtures = inputs.get("fixtures") or []
        params = self.config.params
        model = params.get("model", "qwen3.5-4b")
        rounds = int(params.get("rounds", 4))
        trials = int(params.get("trials", 3))
        alpha = float(params.get("alpha", 0.05))
        component = params.get("component", "cowork:prompt")
        memory_path = params.get("memory_path", "")
        containment = params.get("containment", "verbatim")
        anchor = params.get("anchor", "none")
        anchor_tol = float(params.get("anchor_tol", 0.05))
        cost_ratio = float(params.get("cost_ratio", 0.0))
        proposer = params.get("proposer", "llm")

        if not incumbent:
            return NodeResult(status=NodeStatus.FAILED, error="incumbent_prompt is required")
        if not fixtures:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="fixtures is required (>= 6 fixtures needed for two-sided p < 0.05)",
            )
        if rounds < 1:
            return NodeResult(status=NodeStatus.FAILED, error="rounds must be >= 1")
        if containment not in ("verbatim", "fuzzy"):
            return NodeResult(status=NodeStatus.FAILED, error="containment must be one of: verbatim, fuzzy")
        if anchor not in ("none", "record", "start"):
            return NodeResult(status=NodeStatus.FAILED, error="anchor must be one of: none, record, start")
        if proposer not in ("llm", "local"):
            return NodeResult(status=NodeStatus.FAILED, error="proposer must be one of: llm, local")
        if cost_ratio < 0:
            return NodeResult(status=NodeStatus.FAILED, error="cost_ratio must be >= 0")
        if len(fixtures) < 6:
            logger.warning(
                "prompt-evolution loop: %d fixtures < 6 — paired sign-flip cannot reach p < 0.05",
                len(fixtures),
            )
        if not memory_path:
            logger.warning(
                "prompt-evolution loop: no memory_path — root-cause lessons digest unavailable; "
                "grouped_lessons feedback is a no-op without memory"
            )

        memory = EvolutionMemory(path=memory_path) if memory_path else None
        spec: Dict[str, Any] = {
            "incumbent": incumbent,
            "initial_candidates": initial_candidates,
            "fixtures": list(fixtures),
            "memory": memory,
            "component": component,
            "rounds": rounds,
            "trials": trials,
            "alpha": alpha,
            "containment": containment,
            "anchor": anchor,
            "anchor_tol": anchor_tol,
            "cost_ratio": cost_ratio,
            "proposer": proposer,
            "model": model,
            "temperature": 0.2,
        }

        try:
            outcome = await asyncio.to_thread(self._run_evolution, spec)
        except ValueError as exc:
            # harness kernel rejects invalid parameter combinations loudly
            return NodeResult(status=NodeStatus.FAILED, error=f"prompt-evolution loop rejected parameters: {exc}")

        data = {
            "final_prompt": outcome.get("final_prompt", incumbent),
            "keeps": outcome.get("keeps", 0),
            "rounds": outcome.get("rounds", []),
            "excluded_fixtures": outcome.get("excluded_fixtures", []),
            "invalid_fixtures": outcome.get("invalid_fixtures", []),
            "memory_counts": memory.counts() if memory is not None else {},
        }
        if memory is not None:
            data["root_cause_summary"] = memory.summarize_for(component, grouped=True)
        keeps = data["keeps"]
        logger.info(
            "prompt-evolution loop: rounds=%d keeps=%d final_prompt_len=%d",
            rounds,
            keeps,
            len(data["final_prompt"]),
        )
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data=data,
            summary=f"prompt evolution loop: {keeps} keep(s) over {rounds} round(s)",  # i18n: user-facing
        )
