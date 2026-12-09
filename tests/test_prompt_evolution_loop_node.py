"""rsi/node-evolution-loop: multi-round prompt-evolution loop node.

Wraps fusion-harness evolve_prompt (grouped_lessons=True fixed) as a
cowork AI-processing node: N rounds of propose -> score -> paired-gate
-> record, with the SIM-style root-cause digest fed back to the
proposer. This closes the P4 consumer gap — root_cause_summary becomes
a loop input, not a dangling output. CI-safe: local deterministic
proposer + fake compactor, no model required.
"""

import json

import pytest

from fusion_cowork.engine.node import NodeStatus

pytest.importorskip(
    "fusion_harness.prompt_evolution",
    reason="node requires fusion-harness prompt_evolution kernel",
)

from fusion_cowork.nodes.ai.prompt_evolution_loop import AIPromptEvolutionLoopNode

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


def _node(tmp_path, **extra):
    node = AIPromptEvolutionLoopNode()
    node.config.params.update(
        {
            "model": "test-compactor",
            "trials": 1,
            "memory_path": str(tmp_path / "mem.jsonl"),
            "proposer": "local",
        }
    )
    node.config.params.update(extra)
    return node


def _patch_scores(monkeypatch):
    async def fake_compact(self, model, prompt, fixture, temperature):
        if "verbatim" in prompt:
            return "Pinned rules: " + " | ".join(fixture["rules"]) + "\n" + " ".join(fixture["task_markers"])
        return "Brief summary of the chat."

    from fusion_cowork.nodes.ai import prompt_evolution_loop as pel

    monkeypatch.setattr(pel.AIPromptEvolutionLoopNode, "_compact_once", fake_compact)


@pytest.mark.asyncio
async def test_local_proposer_multi_round_keeps_and_records(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path, rounds=2)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    data = result.data
    assert data["keeps"] >= 1
    assert data["final_prompt"] != BASE
    assert len(data["rounds"]) == 2
    assert (tmp_path / "mem.jsonl").exists()


@pytest.mark.asyncio
async def test_rounds_stop_early_when_no_keep_budget_consumed(tmp_path, monkeypatch):
    # rollback-only fixture: candidate degrades output, gate must refuse
    # every round; loop still runs all rounds and records verdicts
    async def degrading_compact(self, model, prompt, fixture, temperature):
        if "DROPME" in prompt:
            return "Brief summary of the chat."
        return "Brief summary of the chat."

    from fusion_cowork.nodes.ai import prompt_evolution_loop as pel

    monkeypatch.setattr(pel.AIPromptEvolutionLoopNode, "_compact_once", degrading_compact)
    node = _node(tmp_path, rounds=2)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [{"prompt": BASE + " DROPME rules.", "rationale": "worse"}],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["keeps"] == 0
    assert result.data["final_prompt"] == BASE
    assert all(r["verdict"] in ("rollback", "keep", "inconclusive") for r in result.data["rounds"])


@pytest.mark.asyncio
async def test_grouped_lessons_digest_reaches_proposer(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    seen = []

    real_build = AIPromptEvolutionLoopNode._build_proposer

    def spy_build(self, spec):
        inner = real_build(self, spec)

        def propose(incumbent, failures, lessons):
            seen.append(lessons)
            return inner(incumbent, failures, lessons)

        return propose

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_build_proposer", spy_build)
    node = _node(tmp_path, rounds=2)
    await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": SIX,
        }
    )
    assert len(seen) == 2
    # grouped_lessons=True is fixed: round-2 proposer input must be the
    # root-cause GROUP digest, not the raw record digest
    assert "root-cause groups for cowork:prompt" in seen[1]


@pytest.mark.asyncio
async def test_seeded_candidates_consumed_before_proposer(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path, rounds=3)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [{"prompt": GOOD, "rationale": "seed", "predicted_outcomes": ["x"]}],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["rounds"][0]["verdict"] in ("keep", "rollback")
    assert result.data["keeps"] >= 1


def test_loop_node_wraps_harness_kernel_with_grouped_lessons(tmp_path, monkeypatch):
    # the node must call harness evolve_prompt with grouped_lessons=True
    # and pass a token_fn when cost_ratio is set (P1 cost rule)
    import fusion_harness.prompt_evolution as pe_mod

    calls = {}

    def spy(incumbent, fixtures, propose, score_fn, grouped_lessons=False, **kwargs):
        calls["grouped_lessons"] = grouped_lessons
        calls.update(kwargs)
        return {
            "final_prompt": incumbent,
            "keeps": 0,
            "rounds": [],
            "excluded_fixtures": [],
            "invalid_fixtures": [],
        }

    monkeypatch.setattr(pe_mod, "evolve_prompt", spy)
    node = _node(tmp_path, rounds=1, cost_ratio=10.0)

    import asyncio

    asyncio.run(
        node.execute(
            {
                "incumbent_prompt": BASE,
                "initial_candidates": [],
                "fixtures": SIX,
            }
        )
    )
    assert calls.get("grouped_lessons") is True
    assert callable(calls.get("token_fn"))
    assert calls.get("cost_ratio") == 10.0


@pytest.mark.asyncio
async def test_old_harness_without_grouped_lessons_fails_visibly(tmp_path, monkeypatch):
    import fusion_harness.prompt_evolution as pe_mod

    def old_evolve_prompt(incumbent, fixtures, propose, score_fn, **kwargs):
        return {"final_prompt": incumbent, "keeps": 0, "rounds": []}

    monkeypatch.setattr(pe_mod, "evolve_prompt", old_evolve_prompt)
    node = _node(tmp_path, rounds=1)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": SIX,
        }
    )
    assert result.status.value == "failed"
    assert "fusion-harness >= 0.49" in (result.error or "")


@pytest.mark.asyncio
async def test_missing_incumbent_fails_visibly(tmp_path):
    node = _node(tmp_path)
    result = await node.execute({"incumbent_prompt": "", "initial_candidates": [], "fixtures": SIX})
    assert result.status == NodeStatus.FAILED


@pytest.mark.asyncio
async def test_missing_fixtures_fails_visibly(tmp_path):
    node = _node(tmp_path)
    result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": []})
    assert result.status == NodeStatus.FAILED


@pytest.mark.asyncio
async def test_invalid_anchor_fails_visibly(tmp_path):
    node = _node(tmp_path, anchor="best")
    result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": SIX})
    assert result.status.value == "failed"
    assert "anchor" in (result.error or "")


@pytest.mark.asyncio
async def test_invalid_proposer_mode_fails_visibly(tmp_path):
    node = _node(tmp_path, proposer="psychic")
    result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": SIX})
    assert result.status.value == "failed"
    assert "proposer" in (result.error or "")


@pytest.mark.asyncio
async def test_root_cause_summary_in_output(tmp_path, monkeypatch):
    _patch_scores(monkeypatch)
    node = _node(tmp_path, rounds=1)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert "root-cause groups for cowork:prompt" in result.data["root_cause_summary"]


@pytest.mark.asyncio
async def test_llm_proposer_parses_json_candidate(tmp_path, monkeypatch):
    # proposer=llm asks the model for a JSON candidate; the fake proposer
    # chat returns one — node must parse and use it as the round candidate
    _patch_scores(monkeypatch)

    async def fake_proposer_chat(self, model, system, user, temperature):
        return json.dumps({"prompt": GOOD, "rationale": "llm seed", "predicted_outcomes": ["x"]})

    from fusion_cowork.nodes.ai import prompt_evolution_loop as pel

    monkeypatch.setattr(pel.AIPromptEvolutionLoopNode, "_proposer_chat", fake_proposer_chat)
    node = _node(tmp_path, rounds=1, proposer="llm")
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": SIX,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["keeps"] >= 1
    assert result.data["final_prompt"] == GOOD
