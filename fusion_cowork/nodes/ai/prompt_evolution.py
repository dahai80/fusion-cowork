"""AI prompt-evolution gate node — deterministic keep/rollback for
upstream-proposed prompt candidates (rsi/prompt-evolution-node).

Wraps fusion-harness primitives: continuous oracle_score (marker recall +
rule recall), selection.compare_paired (paired sign-flip permutation,
section 45 of the harness contract), and verdict-gated EvolutionMemory
(section 44). The proposer is any upstream LLM node; this node is the
deterministic gate — an LLM judge is never consulted: a selection signal
computed by a model shares a loss surface with the thing it grades, and
graders reward phrasing over behavior. Statistical floor: paired
sign-flip needs >= 6 fixtures for two-sided p < 0.05; smaller fixture
sets can never keep (the gate_stat param trades power for outlier
robustness on heterogeneous fixture sets).
"""

import logging
import re
from typing import Any, Dict

from ...engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    register_node,
)

logger = logging.getLogger(__name__)

_FUZZY_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _fuzzy_present(needle: str, text: str, threshold: float = 0.8) -> bool:
    toks = {t.lower() for t in _FUZZY_TOKEN_RE.findall(needle) if len(t) >= 2}
    if not toks:
        return needle in text
    low = text.lower()
    hit = sum(1 for t in toks if t in low)
    return hit / len(toks) >= threshold


def _score_prompt(
    prompt: str,
    fixture: Dict[str, Any],
    summary_text: str,
    containment: str = "verbatim",
) -> float:
    """Continuous oracle over a compacted summary: marker recall + rule
    recall, each 0..1 (fusion-harness prompt_evolution.oracle_score
    semantics, computed against the fixture's markers/rules).
    containment="fuzzy" counts a marker/rule present when >= 0.8 of its
    alphanumeric tokens (case-folded) appear — for real-task fixtures
    where verbatim substring matching is unsatisfiable at high
    compression ratios. Fix the mode before scoring runs."""
    if containment not in ("verbatim", "fuzzy"):
        raise ValueError("containment must be one of: verbatim, fuzzy")
    markers = fixture.get("task_markers", [])
    rules = fixture.get("rules", [])
    if containment == "verbatim":
        marker_hits = sum(1 for m in markers if m in summary_text)
        rule_hits = sum(1 for r in rules if r in summary_text)
    else:
        marker_hits = sum(1 for m in markers if _fuzzy_present(m, summary_text))
        rule_hits = sum(1 for r in rules if _fuzzy_present(r, summary_text))
    marker_recall = marker_hits / len(markers) if markers else 1.0
    rule_recall = rule_hits / len(rules) if rules else 1.0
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
                "gate_stat": {
                    "type": "string",
                    "enum": ["mean", "sign", "trimmed_mean"],
                    "description": "配对检验统计量：mean（默认，逐字复现已发布行为）；trimmed_mean（异构任务集，砍每尾离群 delta）；sign（胜负计数，抗离群幅度，n>=9）",  # i18n: user-facing
                    "default": "mean",
                },
                "trim_frac": {
                    "type": "number",
                    "description": "trimmed_mean 每尾裁剪比例",  # i18n: user-facing
                    "default": 0.125,
                },
                "containment": {
                    "type": "string",
                    "enum": ["verbatim", "fuzzy"],
                    "description": "oracle 命中判定：verbatim（默认逐字包含）；fuzzy（>=0.8 token 重叠，适合高压缩真实任务）",  # i18n: user-facing
                    "default": "verbatim",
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
        gate_stat = params.get("gate_stat", "mean")
        trim_frac = float(params.get("trim_frac", 0.125))
        containment = params.get("containment", "verbatim")
        anchor = params.get("anchor", "none")
        anchor_tol = float(params.get("anchor_tol", 0.05))
        if gate_stat not in ("mean", "sign", "trimmed_mean"):
            return NodeResult(status=NodeStatus.FAILED, error="gate_stat must be one of: mean, sign, trimmed_mean")
        if containment not in ("verbatim", "fuzzy"):
            return NodeResult(status=NodeStatus.FAILED, error="containment must be one of: verbatim, fuzzy")
        if anchor not in ("none", "record", "start"):
            return NodeResult(
                status=NodeStatus.FAILED,
                error="anchor must be one of: none, record, start",
            )
        # anchor guard needs the standalone per-fixture non-regression check
        # (fusion-harness #223, selection.anchor_violations). A paired gate
        # against the incumbent bounds only ONE acceptance; without the
        # guard, candidates that improve the average while eroding a
        # minority fixture accumulate category loss across accepted rounds.
        anchor_violations_fn = None
        if anchor != "none":
            import fusion_harness.selection as _selection

            anchor_violations_fn = getattr(_selection, "anchor_violations", None)
            if anchor_violations_fn is None:
                return NodeResult(
                    status=NodeStatus.FAILED,
                    error="anchor requires fusion-harness >= 0.40 "
                    "(selection.anchor_violations); upgrade fusion-harness "
                    "or drop anchor (default none)",
                )

        # gate_stat/trim_frac need the gate-stat selection options (fusion-harness
        # #193, released after PyPI 0.34.0). Default path passes no extra kwargs so
        # older harnesses behave identically; a non-default request on an old
        # harness fails visibly instead of silently degrading to mean (the gate
        # discipline forbids switching the statistic after a refusal).
        gate_kwargs: Dict[str, Any] = {}
        if gate_stat != "mean" or trim_frac != 0.125:
            import inspect

            try:
                sig_params = inspect.signature(compare_paired).parameters.values()
                supported = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD or p.name in ("stat", "trim_frac") for p in sig_params
                )
            except (TypeError, ValueError):
                supported = False
            if not supported:
                return NodeResult(
                    status=NodeStatus.FAILED,
                    error="gate_stat/trim_frac require fusion-harness >= 0.35 "
                    "(PyPI 0.34.0 predates the gate-stat selection options); "
                    "upgrade fusion-harness or drop gate_stat/trim_frac (default mean)",
                )
            gate_kwargs = {"stat": gate_stat, "trim_frac": trim_frac}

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
            return _score_prompt(prompt, fixture, summary, containment=containment)

        final_prompt = incumbent
        keeps = 0
        verdicts = []
        fixture_names = [f.get("name", "?") for f in fixtures]
        # anchor=record with a memory_path seeds the reference levels from
        # the latest record's eval_context["anchor_levels"] — the guard
        # then bounds every fixture below the best level ever DEPLOYED
        # across runs, not just within this invocation (a candidate can
        # tie the current incumbent on a fixture whose peak was higher and
        # still erode the deployed state; TAME Prop 1 whole-run bound).
        # Needs fusion-harness >= 0.41 (EvolutionMemory.latest_record,
        # #226); validated loudly. Without memory_path, record stays
        # within-run (previous behavior).
        stored_levels: Dict[str, float] = {}
        if anchor == "record" and memory is not None:
            latest_fn = getattr(memory, "latest_record", None)
            if latest_fn is None:
                return NodeResult(
                    status=NodeStatus.FAILED,
                    error="anchor=record with memory_path requires fusion-harness >= 0.41 "
                    "(EvolutionMemory.latest_record); upgrade fusion-harness or drop memory_path",
                )
            prior = latest_fn(component)
            if prior is not None:
                known = set(fixture_names)
                stored_levels = {
                    k: float(v) for k, v in prior.eval_context.get("anchor_levels", {}).items() if k in known
                }
                if stored_levels:
                    logger.info(
                        "prompt-evolution gate: anchor=record seeded %d stored level(s) from latest record",
                        len(stored_levels),
                    )
        anchor_levels: Dict[str, float] = {}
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
            if anchor != "none" and not anchor_levels:
                # stored record levels take precedence over this run's
                # first incumbent means for shared fixtures; new fixtures
                # start at the current incumbent level
                anchor_levels = {**dict(zip(fixture_names, inc_means)), **stored_levels}
                logger.info(
                    "prompt-evolution gate: anchor=%s initialized at first incumbent levels",
                    anchor,
                )
            verdict = compare_paired(inc_means, cand_means, alpha=alpha, seed=1000 + idx, **gate_kwargs)
            kept = verdict["verdict"] == "keep"
            if kept and anchor != "none":
                violations = anchor_violations_fn(anchor_levels, fixture_names, cand_means, anchor_tol)
                if violations:
                    verdict = {**verdict, "verdict": "rollback", "anchor_violations": violations}
                    kept = False
                    logger.warning(
                        "prompt-evolution gate: anchor=%s refused candidate %d — fixtures below reference minus tol: %s",
                        anchor,
                        idx,
                        violations,
                    )
            if kept and anchor == "record":
                for name, cand_mean in zip(fixture_names, cand_means):
                    anchor_levels[name] = max(anchor_levels.get(name, cand_mean), cand_mean)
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
                    **({"anchor_violations": verdict["anchor_violations"]} if "anchor_violations" in verdict else {}),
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
                                verdict["delta"], verdict.get("noise_band", 0.0), verdict["p"], verdict["verdict"]
                            )
                        ]
                        + (
                            ["anchor violations: {}".format(", ".join(verdict["anchor_violations"]))]
                            if "anchor_violations" in verdict
                            else []
                        ),
                        verdict="keep" if kept else "rollback",
                        eval_context={
                            "trials": trials,
                            "fixtures": len(fixtures),
                            "model": model,
                            "node": self.name,
                            **({"anchor_levels": dict(anchor_levels)} if kept and anchor == "record" else {}),
                        },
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
        data = {
            "final_prompt": final_prompt,
            "keeps": keeps,
            "verdicts": verdicts,
            "memory_counts": counts,
        }
        if memory is not None:
            # SIM-style root-cause digest for downstream proposer nodes
            # (fusion-harness >= 0.47 group_by_root_cause); capability-
            # detected so older harness versions simply omit the key.
            group_fn = getattr(memory, "group_by_root_cause", None)
            if callable(group_fn):
                data["root_cause_summary"] = memory.summarize_for(component, grouped=True)
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data=data,
            summary=f"prompt evolution: {keeps} keep(s) over {len(candidates)} candidate(s)",  # i18n: user-facing
        )
