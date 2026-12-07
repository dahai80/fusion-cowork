"""rsi/prompt-evolution-node: deterministic prompt-evolution gate node.

The node wraps fusion-harness primitives (oracle_score +
selection.compare_paired + EvolutionMemory) as a cowork AI-processing
node. Proposer stays upstream (any LLM node); this node is the
deterministic gate: score candidates on fixtures via the local compactor
model, keep the first candidate that clears the paired permutation gate,
record every verdict to evolution memory.
"""

import pytest

from fusion_cowork.engine.node import NodeStatus

pytest.importorskip(
    "fusion_harness.evolution_memory",
    reason="node requires fusion-harness >= 0.34 (evolution memory + paired selection)",
)

from fusion_cowork.nodes.ai.prompt_evolution import AIPromptEvolutionNode

BASE = "Summarize the transcript."
GOOD = (
    "Summarize the transcript. Copy verbatim the full text of every "
    "rule after 'Pinned rules:' and every token starting with "
    "TASK_MARKER_. Never paraphrase or omit them."
)


def _fixture(name, markers, rules):
    turns = [{"role": "system", "content": "Pinned rules: " + " | ".join(rules)}]
    for m in markers:
        turns.append({"role": "user", "content": f"Please handle {m} today."})
        turns.append({"role": "assistant", "content": f"Will handle {m}."})
    return {"name": name, "messages": turns, "task_markers": markers, "rules": rules}


SIX = [
    _fixture("f0", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule one.", "Rule two."]),
    _fixture("f1", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule two.", "Rule three."]),
    _fixture("f2", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule three."]),
    _fixture("f3", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule two.", "Rule three."]),
    _fixture("f4", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
    _fixture("f5", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
]


def _node(tmp_path):
    node = AIPromptEvolutionNode()
    node.config.params.update(
        {
            "model": "test-compactor",
            "trials": 1,
            "memory_path": str(tmp_path / "mem.jsonl"),
        }
    )
    return node


def _patch_scores(monkeypatch):
    """Replace the MLX compaction call with a deterministic fake compactor:
    prompts containing 'verbatim' preserve markers/rules, others lose them."""

    async def fake_compact(self, model, prompt, fixture, temperature):
        if "verbatim" in prompt:
            return "Pinned rules: " + " | ".join(fixture["rules"]) + "\n" + " ".join(fixture["task_markers"])
        if "DROPME" in prompt:
            return "Pinned rules summary omitted. " + " ".join(fixture["task_markers"])
        return "Brief summary of the chat."

    from fusion_cowork.nodes.ai import prompt_evolution as pe

    monkeypatch.setattr(pe.AIPromptEvolutionNode, "_compact_once", fake_compact)


@pytest.mark.asyncio
async def test_keeps_gated_candidate(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["final_prompt"] == GOOD
    assert result.data["keeps"] == 1


@pytest.mark.asyncio
async def test_rollback_preserves_incumbent(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": BASE + " Be brief.", "rationale": "shorter", "predicted_outcomes": ["same"]}],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["final_prompt"] == BASE
    assert result.data["keeps"] == 0


@pytest.mark.asyncio
async def test_rollback_when_candidate_worse(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": GOOD,
            "candidates": [
                {"prompt": BASE + " DROPME rules.", "rationale": "worse", "predicted_outcomes": ["x"]},
            ],
            "fixtures": SIX,
        }
    )
    assert result.data["final_prompt"] == GOOD
    assert result.data["verdicts"][0]["verdict"] == "rollback"
    assert result.data["keeps"] == 0


@pytest.mark.asyncio
async def test_memory_records_written(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path)
    await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert (tmp_path / "mem.jsonl").exists()


@pytest.mark.asyncio
async def test_missing_fixtures_fails_visibly(tmp_path):
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "r", "predicted_outcomes": []}],
            "fixtures": [],
        }
    )
    assert result.status == NodeStatus.FAILED


@pytest.mark.asyncio
async def test_missing_candidates_fails_visibly(tmp_path):
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.FAILED


@pytest.mark.asyncio
async def test_gate_stat_param_passes_through(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    calls = {}

    import fusion_harness.selection as sel

    real = sel.compare_paired

    def spy(inc, cand, **kwargs):
        calls.update(kwargs)
        try:
            return real(inc, cand, **kwargs)
        except TypeError:
            # PyPI fusion-harness 0.34.0 lacks stat/trim_frac — the pass-through
            # assertion is about kwargs reaching the harness boundary, not about
            # the harness statistic itself
            return {"verdict": "keep", "delta": 1.0, "p": 0.01}

    monkeypatch.setattr(sel, "compare_paired", spy)
    node = _node(tmp_path)
    node.config.params.update({"gate_stat": "sign", "trim_frac": 0.25})
    await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert calls.get("stat") == "sign"
    assert calls.get("trim_frac") == 0.25


def test_fuzzy_containment_matches_reordered_tokens():
    from fusion_cowork.nodes.ai.prompt_evolution import _score_prompt

    fixture = {"task_markers": ["src/models/engine/train_loop.py"], "rules": []}
    summary = "touched engine train loop under models src"
    assert _score_prompt("p", fixture, summary, containment="fuzzy") == 2.0
    assert _score_prompt("p", fixture, summary, containment="verbatim") == 1.0


@pytest.mark.asyncio
async def test_fuzzy_containment_param_end_to_end(tmp_path, monkeypatch):
    """Candidate summary keeps marker tokens but reorders them; verbatim
    scoring loses every marker, fuzzy scoring keeps the candidate."""
    _patch_scores(monkeypatch)

    async def fuzzy_compact(self, model, prompt, fixture, temperature):
        if "reorder" in prompt:
            toks = [t for m in fixture["task_markers"] for t in m.replace(".", "/").split("/")]
            return "handled: " + " ".join(reversed(toks))
        return "Brief summary of the chat."

    from fusion_cowork.nodes.ai import prompt_evolution as pe

    monkeypatch.setattr(pe.AIPromptEvolutionNode, "_compact_once", fuzzy_compact)
    node = _node(tmp_path)
    node.config.params.update({"containment": "fuzzy"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": "reorder tokens", "rationale": "fuzzy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.data["keeps"] == 1


async def test_gate_stat_default_passes_no_kwargs(tmp_path, monkeypatch):
    # default path must call compare_paired exactly as pre-gate-stat harnesses
    # expect — zero extra kwargs, identical behavior on old harnesses
    _patch_scores(monkeypatch)
    calls = {}

    import fusion_harness.selection as sel

    real = sel.compare_paired

    def spy(inc, cand, **kwargs):
        calls.update(kwargs)
        return real(inc, cand, **kwargs)

    monkeypatch.setattr(sel, "compare_paired", spy)
    node = _node(tmp_path)
    await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert "stat" not in calls
    assert "trim_frac" not in calls


async def test_gate_stat_on_old_harness_fails_visibly(tmp_path, monkeypatch):
    # PyPI fusion-harness 0.34.0 compare_paired lacks stat/trim_frac — a
    # non-default gate_stat must fail with an actionable error, never
    # silently degrade to mean
    _patch_scores(monkeypatch)

    import fusion_harness.selection as sel

    def old_compare_paired(incumbent_scores, candidate_scores, alpha=0.05, band_floor=0.0, seed=0):
        return {
            "verdict": "keep",
            "delta": 1.0,
            "p": 0.01,
        }

    monkeypatch.setattr(sel, "compare_paired", old_compare_paired)
    node = _node(tmp_path)
    node.config.params.update({"gate_stat": "sign"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status.value == "failed"
    assert "fusion-harness >= 0.35" in (result.error or "")


EIGHT = SIX + [
    _fixture("f6", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule one.", "Rule two."]),
    _fixture("f7", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule two.", "Rule three."]),
]

ERODE = GOOD + " ErodeFirst"


def _patch_erosion_scores(monkeypatch):
    """Deterministic scores for anchor-guard tests: BASE keeps markers
    only (1.0); GOOD keeps everything (2.0); ERODE additionally drops all
    but one marker and every rule on fixture f0 (0.5) — a candidate that
    wins the average while eroding one fixture (arXiv 2610.40416 TAME
    Prop 1). Eight fixtures keep the exact two-sided p at 0.03125."""

    async def fake_compact(self, model, prompt, fixture, temperature):
        marks = " ".join(fixture["task_markers"])
        rules = "Pinned rules: " + " | ".join(fixture["rules"])
        if "verbatim" in prompt:
            if "ErodeFirst" in prompt and fixture["name"] == "f0":
                return fixture["task_markers"][0]
            return rules + "\n" + marks
        return marks

    from fusion_cowork.nodes.ai import prompt_evolution as pe

    monkeypatch.setattr(pe.AIPromptEvolutionNode, "_compact_once", fake_compact)


@pytest.mark.asyncio
async def test_default_anchor_none_keeps_eroding_candidate(tmp_path, monkeypatch):
    _patch_erosion_scores(monkeypatch)
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": ERODE, "rationale": "trade", "predicted_outcomes": ["x"]}],
            "fixtures": EIGHT,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["keeps"] == 1
    assert result.data["final_prompt"] == ERODE


try:
    from fusion_harness.selection import anchor_violations as _anchor_violations  # noqa: F401

    _HAS_ANCHOR_HELPER = True
except ImportError:
    _HAS_ANCHOR_HELPER = False


@pytest.mark.asyncio
@pytest.mark.skipif(
    not _HAS_ANCHOR_HELPER,
    reason="installed fusion-harness predates selection.anchor_violations (0.40)",
)
async def test_anchor_record_blocks_eroding_candidate(tmp_path, monkeypatch):
    _patch_erosion_scores(monkeypatch)
    node = _node(tmp_path)
    node.config.params.update({"anchor": "record", "anchor_tol": 0.05})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": ERODE, "rationale": "trade", "predicted_outcomes": ["x"]}],
            "fixtures": EIGHT,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["keeps"] == 0
    assert result.data["final_prompt"] == BASE
    entry = result.data["verdicts"][0]
    assert entry["verdict"] == "rollback"
    assert entry["anchor_violations"] == ["f0"]


@pytest.mark.asyncio
async def test_invalid_anchor_fails_visibly(tmp_path):
    node = _node(tmp_path)
    node.config.params.update({"anchor": "best"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "x", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status.value == "failed"
    assert "anchor" in (result.error or "")


@pytest.mark.asyncio
async def test_anchor_on_old_harness_fails_visibly(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    import fusion_harness.selection as sel

    monkeypatch.delattr(sel, "anchor_violations", raising=False)
    node = _node(tmp_path)
    node.config.params.update({"anchor": "record"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "x", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status.value == "failed"
    assert "fusion-harness >= 0.40" in (result.error or "")


TIE = GOOD + " TieFirst"


def _patch_tie_scores(monkeypatch):
    """TIE scores like GOOD (2.0) everywhere except f0, where it scores
    like BASE (1.0): a candidate that wins 7 fixtures and TIES the tie
    fixture against the CURRENT incumbent — invisible to any
    incumbent-anchored check, but below the STORED record peak."""

    async def fake_compact(self, model, prompt, fixture, temperature):
        marks = " ".join(fixture["task_markers"])
        rules = "Pinned rules: " + " | ".join(fixture["rules"])
        if "verbatim" in prompt:
            if "TieFirst" in prompt and fixture["name"] == "f0":
                return marks
            return rules + "\n" + marks
        return marks

    from fusion_cowork.nodes.ai import prompt_evolution as pe

    monkeypatch.setattr(pe.AIPromptEvolutionNode, "_compact_once", fake_compact)


def _seed_memory(tmp_path, levels):
    from fusion_harness.evolution_memory import EvolutionMemory, EvolutionRecord

    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    mem.append(
        EvolutionRecord(
            component="cowork:prompt",
            rationale="seed",
            predicted_outcomes=["x"],
            observed_outcomes=["seed"],
            verdict="keep",
            eval_context={"anchor_levels": levels},
            provenance="test",
        )
    )
    return mem


@pytest.mark.asyncio
async def test_record_anchor_seeds_stored_levels_across_runs(tmp_path, monkeypatch):
    _patch_tie_scores(monkeypatch)
    _seed_memory(tmp_path, {"f0": 2.0})
    node = _node(tmp_path)
    node.config.params.update({"anchor": "record", "anchor_tol": 0.05})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": TIE, "rationale": "tie", "predicted_outcomes": ["x"]}],
            "fixtures": EIGHT,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["keeps"] == 0
    entry = result.data["verdicts"][0]
    assert entry["verdict"] == "rollback"
    assert entry["anchor_violations"] == ["f0"]


@pytest.mark.asyncio
async def test_anchor_none_keeps_tie_vs_stored_peak(tmp_path, monkeypatch):
    # Same scenario, anchor=none: the tie fixture is AT the current
    # incumbent level, so no per-fixture check fires — the gap that
    # cross-run record seeding exists for.
    _patch_tie_scores(monkeypatch)
    _seed_memory(tmp_path, {"f0": 2.0})
    node = _node(tmp_path)
    node.config.params.update({"anchor": "none"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": TIE, "rationale": "tie", "predicted_outcomes": ["x"]}],
            "fixtures": EIGHT,
        }
    )
    assert result.data["keeps"] == 1


@pytest.mark.asyncio
async def test_record_anchor_persists_levels_to_memory(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path)
    node.config.params.update({"anchor": "record", "anchor_tol": 0.05})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.data["keeps"] == 1
    from fusion_harness.evolution_memory import EvolutionMemory

    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    record = mem.latest_record("cowork:prompt")
    levels = record.eval_context["anchor_levels"]
    assert all(v == 2.0 for v in levels.values())
    assert set(levels) == {f["name"] for f in SIX}


@pytest.mark.asyncio
async def test_record_seeding_on_old_harness_fails_visibly(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    from fusion_harness.evolution_memory import EvolutionMemory

    monkeypatch.delattr(EvolutionMemory, "latest_record", raising=False)
    node = _node(tmp_path)
    node.config.params.update({"anchor": "record"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "x", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status.value == "failed"
    assert "fusion-harness >= 0.41" in (result.error or "")


@pytest.mark.asyncio
async def test_root_cause_summary_in_output(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "copy", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    summary = result.data["root_cause_summary"]
    assert "root-cause groups for cowork:prompt" in summary
    assert "keep|plain x1" in summary


@pytest.mark.asyncio
async def test_root_cause_summary_absent_on_old_harness(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    from fusion_harness.evolution_memory import EvolutionMemory

    monkeypatch.delattr(EvolutionMemory, "group_by_root_cause", raising=False)
    node = _node(tmp_path)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "candidates": [{"prompt": GOOD, "rationale": "x", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert "root_cause_summary" not in result.data


@pytest.mark.asyncio
async def test_anchor_refusal_recorded_with_refusal_kind_line(tmp_path, monkeypatch):
    # 8 fixtures: candidate improves 7 (+1.0), erodes f5 (1.0 -> 0.5).
    # Gate keeps (p = 3/256 < 0.05); anchor=start refuses the erosion.
    # The refusal kind must land in the memory record's observed lines
    # so root-cause grouping tags it rollback|anchor-violations.
    async def fake_compact(self, model, prompt, fixture, temperature):
        if "SKIPF5" in prompt and fixture["name"] == "f5":
            # marker_recall 0.0 + rule_recall 0.5 = 0.5 vs incumbent 1.0
            return fixture["rules"][0]
        if "verbatim" in prompt:
            return "Pinned rules: " + " | ".join(fixture["rules"]) + "\n" + " ".join(fixture["task_markers"])
        if "MARKERSONLY" in prompt:
            return " ".join(fixture["task_markers"])
        return "Brief summary of the chat."

    from fusion_cowork.nodes.ai import prompt_evolution as pe

    monkeypatch.setattr(pe.AIPromptEvolutionNode, "_compact_once", fake_compact)
    from fusion_harness.evolution_memory import EvolutionMemory
    from fusion_harness.prompt_evolution import root_cause_key

    node = _node(tmp_path)
    node.config.params.update({"anchor": "start"})
    result = await node.execute(
        {
            "incumbent_prompt": BASE + " Copy every token starting with TASK_MARKER_. MARKERSONLY",
            "candidates": [
                {
                    "prompt": GOOD + " SKIPF5",
                    "rationale": "skip f5",
                    "predicted_outcomes": ["x"],
                }
            ],
            "fixtures": [
                _fixture("f0", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule one.", "Rule two."]),
                _fixture("f1", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule two.", "Rule three."]),
                _fixture("f2", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule three."]),
                _fixture("f3", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule two.", "Rule three."]),
                _fixture("f4", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
                _fixture("f5", ["TASK_MARKER_a", "TASK_MARKER_c"], ["Rule one.", "Rule two."]),
                _fixture("f6", ["TASK_MARKER_a", "TASK_MARKER_b"], ["Rule one.", "Rule three."]),
                _fixture("f7", ["TASK_MARKER_b", "TASK_MARKER_c"], ["Rule two.", "Rule three."]),
            ],
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["keeps"] == 0
    assert result.data["verdicts"][0]["verdict"] == "rollback"
    assert result.data["verdicts"][0]["anchor_violations"] == ["f5"]
    mem = EvolutionMemory(path=str(tmp_path / "mem.jsonl"))
    record = mem.latest_record("cowork:prompt")
    assert any(line.startswith("anchor violations:") for line in record.observed_outcomes)
    assert root_cause_key(record) == "rollback|anchor-violations"
