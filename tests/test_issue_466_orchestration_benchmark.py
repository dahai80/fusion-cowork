"""issue #466 (W8): orchestration quality benchmark — deterministic scenarios run through the real
WorkflowEngine, score=100 is the CI gate.

Covers: full-score scenarios, single-scenario filtering, probe-node idempotent registration, CLI command.
"""

from __future__ import annotations

from fusion_cowork.benchmark.orchestration import (
    OrchestrationBenchmark,
    _ensure_probe_nodes,
)

ALL_SCENARIOS = [
    "linear_chain",
    "diamond_fanout",
    "retry_on_failure",
    "wave_parallel",
    "sub_workflow_nesting",
    "type_coercion",
]


def test_full_run_score_100():
    result = OrchestrationBenchmark().run()
    assert result["benchmark"] == "orchestration"
    assert result["total"] == len(ALL_SCENARIOS)
    assert result["failed"] == 0, [r for r in result["results"] if not r["ok"]]
    assert result["score"] == 100.0


def test_each_scenario_passes_individually():
    bench = OrchestrationBenchmark()
    for name in ALL_SCENARIOS:
        result = bench.run([name])
        assert result["passed"] == 1, (name, result["results"])
        assert result["results"][0]["ok"], (name, result["results"][0]["detail"])


def test_probe_registration_idempotent():
    _ensure_probe_nodes()
    _ensure_probe_nodes()
    from fusion_cowork.engine.node import NodeRegistry

    for probe in ("bench_echo", "bench_count", "bench_flaky", "bench_gate", "bench_slow", "bench_barrier"):
        assert NodeRegistry.get(probe) is not None


def test_cli_orchestration_command():
    from click.testing import CliRunner

    from fusion_cowork.cli import cli

    runner = CliRunner()
    res = runner.invoke(cli, ["benchmark", "orchestration"])
    assert res.exit_code == 0, res.output
    assert '"score": 100.0' in res.output


def test_cli_single_scenario_filter():
    from click.testing import CliRunner

    from fusion_cowork.cli import cli

    runner = CliRunner()
    res = runner.invoke(cli, ["benchmark", "orchestration", "-s", "linear_chain"])
    assert res.exit_code == 0, res.output
    assert '"total": 1' in res.output


def test_wave_parallel_barrier_concurrent():
    # CI-flake fix (issue #466 follow-up): wave_parallel uses a rendezvous barrier
    # instead of the wall-clock ratio check — three barrier nodes in one wave can
    # only all succeed if the engine truly schedules them concurrently; no timing
    # dependence under CI load
    bench = OrchestrationBenchmark()
    result = bench.run(["wave_parallel"])
    assert result["results"][0]["ok"], result["results"][0]["detail"]
    assert "concurrency=3" in result["results"][0]["detail"]


async def test_bench_barrier_serial_times_out():
    # a lone barrier node has no rendezvous partners — must fail visibly, not hang
    import asyncio

    from fusion_cowork.benchmark.orchestration import _ensure_probe_nodes
    from fusion_cowork.engine.node import NodeConfig, NodeRegistry

    _ensure_probe_nodes()
    node = NodeRegistry.create("bench_barrier", config=NodeConfig())
    res = await asyncio.wait_for(node.execute({}), timeout=10)
    assert res.status.value == "failed"
    assert "serially" in (res.error or "")
