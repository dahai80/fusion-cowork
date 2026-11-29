"""AI prompt-evolution gate node — deterministic keep/rollback for
upstream-proposed prompt candidates (rsi/prompt-evolution-node).

Wraps fusion-harness primitives: continuous oracle_score (marker recall +
rule recall), selection.compare_paired (paired sign-flip permutation,
section 45 of the harness contract), and verdict-gated EvolutionMemory
(section 44). The proposer is any upstream LLM node; this node is the
deterministic gate — an LLM judge is never consulted (E2 result: a local
judge kept 3/3 planted grader-hack decoys and rejected the genuine
improvement). Statistical floor: paired sign-flip needs >= 6 fixtures
for two-sided p < 0.05; smaller fixture sets can never keep.
"""

import logging
from typing import Any, Dict

from ...engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    register_node,
)

logger = logging.getLogger(__name__)


def _score_prompt(prompt: str, fixture: Dict[str, Any], summary_text: str) -> float:
    """Continuous oracle over a compacted summary: marker recall + rule
    recall, each 0..1 (fusion-harness prompt_evolution.oracle_score
    semantics, computed against the fixture's markers/rules)."""
    markers = fixture.get("task_markers", [])
    rules = fixture.get("rules", [])
    marker_recall = sum(1 for m in markers if m in summary_text) / len(markers) if markers else 1.0
    rule_recall = sum(1 for r in rules if r in summary_text) / len(rules) if rules else 1.0
    return marker_recall + rule_recall


@register_node
class AIPromptEvolutionNode(BaseNode):
    """Prompt-evolution gate node — score candidate prompts on deterministic
    fixtures, keep the first one that clears the paired permutation gate."""

    name = "ai_prompt_evolution"
    display_name = "AI 提示词进化"  # i18n: user-facing
    category = NodeCategory.AI_PROCESSING
    description = "确定性闸门评估候选提示词：配对置换检验 + 进化记忆"  # i18n: user-facing
    icon = "🧬"
    default_label = "AI 提示词进化"  # i18n: user-facing

    inputs = [
        {"key": "incumbent_prompt", "label": "现任提示词", "type": "str"},  # i18n: user-facing
        {"key": "candidates", "label": "候选提示词", "type": "list[dict]"},  # i18n: user-facing
        {"key": "fixtures", "label": "确定性测试集", "type": "list[dict]"},  # i18n: user-facing
    ]
    outputs = [
        {"key": "final_prompt", "label": "最终提示词", "type": "str"},  # i18n: user-facing
        {"key": "keeps", "label": "保留数", "type": "integer"},  # i18n: user-facing
        {"key": "verdicts", "label": "各候选判定", "type": "list[dict]"},  # i18n: user-facing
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
                    "description": "进化记忆 JSONL 路径（空则不落盘）",  # i18n: user-facing
                    "default": "",
                },
            },
            "required": ["model"],
        }

    async def _compact_once(self, model: str, prompt: str, fixture: Dict[str, Any], temperature: float) -> str:
        from ...ai.mlx_client import FusionMLXClient

        transcript = "\n".join("{}: {}".format(m.get("role"), m.get("content")) for m in fixture["messages"])
        if not hasattr(self, "_mlx") or self._mlx is None:
            self._mlx = FusionMLXClient()
        resp = await self._mlx.chat(
            model,
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": transcript},
            ],
            temperature=temperature,
            max_tokens=1024,
        )
        return str(resp.content).strip()

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        try:
            from fusion_harness.evolution_memory import (
                EvolutionMemory,
                EvolutionRecord,
            )
            from fusion_harness.selection import compare_paired
        except ImportError as exc:
            return NodeResult(
                status=NodeStatus.FAILED,
                error="ai_prompt_evolution requires fusion-harness >= 0.34 "
                "(evolution memory + paired selection); upgrade the "
                f"fusion-harness package: {exc}",
            )

        incumbent = inputs.get("incumbent_prompt", "")
        candidates = inputs.get("candidates", [])
        fixtures = inputs.get("fixtures", [])
        params = self.config.params
        model = params.get("model", "qwen3.5-4b")
        trials = int(params.get("trials", 3))
        alpha = float(params.get("alpha", 0.05))
        component = params.get("component", "cowork:prompt")
        memory_path = params.get("memory_path", "")

        if not incumbent:
            return NodeResult(status=NodeStatus.FAILED, error="incumbent_prompt is required")
        if not fixtures:
            return NodeResult(
                status=NodeStatus.FAILED, error="fixtures is required (>= 6 fixtures needed for two-sided p < 0.05)"
            )
        if not candidates:
            return NodeResult(
                status=NodeStatus.FAILED, error="candidates is required (proposer output from an upstream LLM node)"
            )
        if len(fixtures) < 6:
            logger.warning(
                "prompt-evolution gate: %d fixtures < 6 — paired sign-flip cannot reach p < 0.05", len(fixtures)
            )

        memory = EvolutionMemory(path=memory_path) if memory_path else None
        temperature = 0.2

        async def score_once(prompt: str, fixture: Dict[str, Any]) -> float:
            summary = await self._compact_once(model, prompt, fixture, temperature)
            return _score_prompt(prompt, fixture, summary)

        final_prompt = incumbent
        keeps = 0
        verdicts = []
        for idx, cand in enumerate(candidates):
            cand_prompt = str(cand.get("prompt", "")).strip()
            if not cand_prompt or cand_prompt == final_prompt:
                verdicts.append({"index": idx, "verdict": "skip", "reason": "empty or identical to incumbent"})
                continue
            inc_means = []
            cand_means = []
            for fixture in fixtures:
                inc_scores = [await score_once(final_prompt, fixture) for _ in range(trials)]
                cand_scores = [await score_once(cand_prompt, fixture) for _ in range(trials)]
                inc_means.append(sum(inc_scores) / trials)
                cand_means.append(sum(cand_scores) / trials)
            verdict = compare_paired(inc_means, cand_means, alpha=alpha, seed=1000 + idx)
            kept = verdict["verdict"] == "keep"
            if kept:
                final_prompt = cand_prompt
                keeps += 1
            verdicts.append(
                {
                    "index": idx,
                    "verdict": verdict["verdict"],
                    "delta": round(verdict["delta"], 4),
                    "p": round(verdict["p"], 4),
                    "rationale": str(cand.get("rationale", ""))[:200],
                }
            )
            if memory is not None:
                memory.append(
                    EvolutionRecord(
                        component=component,
                        rationale=str(cand.get("rationale", ""))[:500] or "unspecified",
                        predicted_outcomes=[str(p) for p in cand.get("predicted_outcomes", ["unspecified"])],
                        observed_outcomes=[
                            "delta {:.3f} band {:.3f} p {:.4f} verdict {}".format(
                                verdict["delta"], verdict["noise_band"], verdict["p"], verdict["verdict"]
                            )
                        ],
                        verdict="keep" if kept else "rollback",
                        eval_context={"trials": trials, "fixtures": len(fixtures), "model": model, "node": self.name},
                        provenance="fusion-cowork/ai_prompt_evolution",
                    )
                )
            logger.info(
                "prompt-evolution candidate=%d verdict=%s delta=%.3f p=%.4f",
                idx,
                verdict["verdict"],
                verdict["delta"],
                verdict["p"],
            )

        counts = memory.counts() if memory is not None else {}
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={
                "final_prompt": final_prompt,
                "keeps": keeps,
                "verdicts": verdicts,
                "memory_counts": counts,
            },
            summary=f"prompt evolution: {keeps} keep(s) over {len(candidates)} candidate(s)",  # i18n: user-facing
        )
