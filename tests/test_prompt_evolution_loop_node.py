"""rsi/node-evolution-loop: multi-round prompt-evolution loop node.

Wraps fusion-harness evolve_prompt (grouped_lessons=True fixed) as a
cowork AI-processing node: N rounds of propose -> score -> paired-gate
-> record, with the SIM-style root-cause digest fed back to the
proposer. This closes the P4 consumer gap — root_cause_summary becomes
a loop input, not a dangling output. CI-safe: local deterministic
proposer + fake compactor, no model required.
"""

import asyncio
import json
from types import SimpleNamespace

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
    async def fake_compact(self, model, prompt, fixture, temperature, seed=0):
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
    async def degrading_compact(self, model, prompt, fixture, temperature, seed=0):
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

    async def fake_proposer_chat(self, model, system, user, temperature, seed=0):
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


@pytest.mark.asyncio
async def test_json_exact_scores_semantic_equality_without_marker_oracles(tmp_path, monkeypatch):
    fixture = {
        "name": "repair-0",
        "messages": [{"role": "user", "content": '{"name": Ada,}'}],
        "expected_json": {"name": "Ada"},
    }

    async def fake_compact(self, model, prompt, fixture, temperature, seed=0):
        if "Return only a JSON object." in prompt:
            return '{"name": "Ada"}'
        return "not json"

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_compact_once", fake_compact)
    node = _node(tmp_path, rounds=1, trials=1, scorer="json_exact", temperature=0.0)
    result = await node.execute(
        {
            "incumbent_prompt": "Return repaired JSON.",
            "initial_candidates": [{"prompt": "Return only a JSON object.", "rationale": "format"}],
            "fixtures": [fixture] * 6,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["rounds"][0]["delta"] == 1.0


@pytest.mark.asyncio
async def test_json_exact_scores_malformed_output_as_zero(tmp_path, monkeypatch):
    async def fake_compact(self, model, prompt, fixture, temperature, seed=0):
        return "not json"

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_compact_once", fake_compact)
    node = _node(tmp_path, rounds=1, scorer="json_exact", scorer_retries=0)
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [{"prompt": GOOD, "rationale": "candidate"}],
            "fixtures": [{"name": "bad-json", "messages": [], "expected_json": {"name": "Ada"}}] * 6,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert result.data["rounds"][0]["delta"] == 0.0


@pytest.mark.asyncio
async def test_sampling_seed_and_retries_reach_inference_and_gate(tmp_path, monkeypatch):
    payloads = []

    class FakeClient:
        async def chat(self, model, messages, **kwargs):
            payloads.append(kwargs)
            return SimpleNamespace(content="Pinned rules: Rule one. | Rule two. TASK_MARKER_a TASK_MARKER_b")

        async def close(self):
            pass

    import fusion_harness.prompt_evolution as pe_mod

    from fusion_cowork.ai import mlx_client

    monkeypatch.setattr(mlx_client, "FusionMLXClient", FakeClient)
    calls = {}

    def spy_evolve(incumbent, fixtures, propose, score_fn, grouped_lessons=False, **kwargs):
        calls.update(kwargs)
        calls["score_fn"] = score_fn
        return {"final_prompt": BASE, "keeps": 0, "rounds": [], "excluded_fixtures": [], "invalid_fixtures": []}

    monkeypatch.setattr(pe_mod, "evolve_prompt", spy_evolve)
    node = _node(tmp_path, rounds=1, temperature=0.0, seed=42, scorer_retries=3)
    captured = {}
    real_run = node._run_evolution

    def capture_run(spec):
        captured.update(spec)
        return real_run(spec)

    monkeypatch.setattr(node, "_run_evolution", capture_run)
    result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": SIX})
    assert result.status == NodeStatus.SUCCESS
    import asyncio

    await asyncio.to_thread(calls["score_fn"], BASE, SIX[0])
    assert calls["seed"] == 42
    assert calls["scorer_retries"] == 3
    assert payloads and all(p["temperature"] == 0.0 and p["seed"] == 42 for p in payloads)


@pytest.mark.asyncio
async def test_json_failure_lines_reach_memory_conditioned_proposer(tmp_path, monkeypatch):
    captured = {}

    def fake_evolve(incumbent, fixtures, propose, score_fn, grouped_lessons=False, **kwargs):
        captured.update(kwargs)
        return {"final_prompt": BASE, "keeps": 0, "rounds": [], "excluded_fixtures": [], "invalid_fixtures": []}

    import fusion_harness.prompt_evolution as pe_mod

    monkeypatch.setattr(pe_mod, "evolve_prompt", fake_evolve)
    fixture = {
        "name": "repair-0",
        "messages": [{"role": "user", "content": '{"name": Ada,}'}],
        "expected_json": {"name": "Ada"},
    }

    async def fake_compact(self, model, prompt, fixture, temperature, seed=0):
        return 'Return only JSON. {"name": "Ada"}'

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_compact_once", fake_compact)
    node = _node(tmp_path, scorer="json_exact", temperature=0.0)
    result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": [fixture] * 6})
    assert result.status == NodeStatus.SUCCESS
    failures = await asyncio.to_thread(captured["failure_fn"], BASE, [fixture])
    assert failures == ["repair-0: output is not valid JSON"]
    assert captured["compact_fn"] is None


@pytest.mark.asyncio
async def test_json_exact_rejects_nonfinite_and_null_malformed_matches(tmp_path, monkeypatch):
    captured = {}

    def fake_evolve(incumbent, fixtures, propose, score_fn, grouped_lessons=False, **kwargs):
        captured["failure_fn"] = kwargs["failure_fn"]
        return {"final_prompt": incumbent, "keeps": 0, "rounds": [], "excluded_fixtures": [], "invalid_fixtures": []}

    import fusion_harness.prompt_evolution as pe_mod

    monkeypatch.setattr(pe_mod, "evolve_prompt", fake_evolve)

    async def fake_compact(self, model, prompt, fixture, temperature, seed=0):
        return '{"value": NaN}'

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_compact_once", fake_compact)
    fixture = {"name": "nonfinite", "messages": [], "expected_json": {"value": 0.0}}
    node = _node(tmp_path, rounds=1, scorer="json_exact")
    result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": [fixture] * 6})
    assert result.status == NodeStatus.SUCCESS
    failures = await asyncio.to_thread(captured["failure_fn"], BASE, [fixture])
    assert failures == ["nonfinite: output is not valid JSON"]


@pytest.mark.asyncio
async def test_omitted_seed_preserves_unseeded_model_requests(tmp_path, monkeypatch):
    payloads = []

    class FakeClient:
        async def chat(self, model, messages, **kwargs):
            payloads.append(kwargs)
            return SimpleNamespace(content="not json")

        async def close(self):
            pass

    import fusion_harness.prompt_evolution as pe_mod

    from fusion_cowork.ai import mlx_client

    monkeypatch.setattr(mlx_client, "FusionMLXClient", FakeClient)

    def spy_evolve(incumbent, fixtures, propose, score_fn, grouped_lessons=False, **kwargs):
        score_fn(incumbent, fixtures[0])
        return {"final_prompt": incumbent, "keeps": 0, "rounds": [], "excluded_fixtures": [], "invalid_fixtures": []}

    monkeypatch.setattr(pe_mod, "evolve_prompt", spy_evolve)
    node = _node(tmp_path, scorer="json_exact")
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": [{"name": "plain", "messages": [], "expected_json": {"ok": True}}] * 6,
        }
    )
    assert result.status == NodeStatus.SUCCESS
    assert payloads and all("seed" not in payload for payload in payloads)


@pytest.mark.asyncio
async def test_json_exact_rejects_null_expected_value(tmp_path, monkeypatch):
    def fail_if_called(self, spec):
        raise AssertionError("validation must reject null expected_json before model execution")

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_run_evolution", fail_if_called)
    node = _node(tmp_path, scorer="json_exact")
    result = await node.execute(
        {
            "incumbent_prompt": BASE,
            "initial_candidates": [],
            "fixtures": [{"name": "null", "messages": [], "expected_json": None}] * 6,
        }
    )
    assert result.status == NodeStatus.FAILED
    assert "non-null JSON value" in result.error


@pytest.mark.asyncio
async def test_invalid_sampling_and_scorer_controls_fail_visibly(tmp_path):
    cases = [
        ({"temperature": 2.1}, "temperature"),
        ({"scorer_retries": -1}, "scorer_retries"),
        ({"scorer": "json_exact"}, "expected_json"),
        ({"scorer": "unknown"}, "scorer"),
    ]
    for params, message in cases:
        node = _node(tmp_path, rounds=1, **params)
        result = await node.execute({"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": SIX})
        assert result.status == NodeStatus.FAILED
        assert message in result.error


def test_prompt_evolution_plugin_dependency_matches_kernel_requirement():
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = data["project"]["optional-dependencies"]["plugins"]
    assert any(requirement == "fusion-harness>=0.60.1" for requirement in requirements)


def test_lesson_conditioned_proposer_switches_after_rollback():
    from fusion_cowork.nodes.ai import prompt_evolution_loop as pel

    node = AIPromptEvolutionLoopNode()
    spec = {"proposer": "local_memory", "model": "unused", "temperature": 0.0, "initial_candidates": []}
    propose = node._build_proposer(spec)
    before = propose(BASE, [], "")
    after = propose(BASE, [], "root-cause groups for cowork:prompt\n- rollback|plain x1")
    assert before["prompt"] != after["prompt"]
    assert after["prompt"] != before["prompt"] + " " + pel._VERBATIM_CLAUSE


@pytest.mark.asyncio
async def test_lesson_memory_arm_differs_from_reset_arm(tmp_path, monkeypatch):
    from fusion_cowork.nodes.ai import prompt_evolution_loop as pel

    async def fake_compact(self, model, prompt, fixture, temperature, seed=0):
        if "never paraphrase" in prompt.lower():
            return "Brief summary of the chat."
        return "Pinned rules: " + " | ".join(fixture["rules"]) + "\n" + " ".join(fixture["task_markers"])

    monkeypatch.setattr(AIPromptEvolutionLoopNode, "_compact_once", fake_compact)
    payloads = {"incumbent_prompt": BASE, "initial_candidates": [], "fixtures": SIX}
    inherited = _node(tmp_path, rounds=2, proposer="local_memory")
    seen = []
    real_build = inherited._build_proposer

    def capture_proposals(spec):
        inner = real_build(spec)

        def propose(incumbent, failures, lessons):
            proposal = inner(incumbent, failures, lessons)
            seen.append(proposal["prompt"])
            return proposal

        return propose

    monkeypatch.setattr(inherited, "_build_proposer", capture_proposals)
    inherited_result = await inherited.execute(payloads)
    reset = _node(tmp_path, rounds=2, proposer="local_memory", memory_path="")
    reset_result = await reset.execute(payloads)
    assert inherited_result.status == NodeStatus.SUCCESS
    assert reset_result.status == NodeStatus.SUCCESS
    assert seen == [BASE + " " + pel._VERBATIM_CLAUSE, BASE]
    assert reset_result.data["rounds"] != inherited_result.data["rounds"]
