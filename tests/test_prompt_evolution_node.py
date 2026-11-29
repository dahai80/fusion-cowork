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
