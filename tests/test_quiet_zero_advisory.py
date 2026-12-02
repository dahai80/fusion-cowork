# Quiet-zero advisory tests (factory-theory T3 / scenario-decorrelation
# finding): a tool that exits 0 while its output reports zero-count
# completion ("matched: 0", "0 items", "nothing to update") is the classic
# silent-failure encoding. The node attaches quiet_zero_patterns to result
# data and appends an advisory to the success summary. Advisory only:
# status never changes.


from fusion_cowork.engine.node import NodeConfig, NodeRegistry, NodeStatus
from fusion_cowork.nodes import tools  # noqa: F401  # register tool nodes
from fusion_cowork.nodes.tools.tool_nodes import _detect_quiet_zero_patterns


class TestDetectQuietZeroPatterns:
    def test_key_value_zero(self):
        assert _detect_quiet_zero_patterns("sync finished (matched: 0)") == ["matched: 0"]

    def test_equals_form(self):
        assert _detect_quiet_zero_patterns("status: ok\nupdated=0") == ["updated=0"]

    def test_zero_count_noun(self):
        hits = _detect_quiet_zero_patterns("0 records synced")
        assert hits == ["0 records"]

    def test_nothing_to_update(self):
        assert _detect_quiet_zero_patterns("publish finished (nothing to update)") == ["nothing to update"]

    def test_no_changes(self):
        assert _detect_quiet_zero_patterns("done, no changes") == ["no changes"]

    def test_large_counts_not_flagged(self):
        assert _detect_quiet_zero_patterns("matched: 120 records processed") == []

    def test_nonzero_small_counts_not_flagged(self):
        assert _detect_quiet_zero_patterns("matched: 1 record") == []

    def test_case_insensitive(self):
        assert _detect_quiet_zero_patterns("Matched: 0 items") == ["matched: 0"]

    def test_empty_output(self):
        assert _detect_quiet_zero_patterns("") == []

    def test_plain_success_output_not_flagged(self):
        assert _detect_quiet_zero_patterns("all 120 users synced successfully") == []

    def test_multiple_hits_capped_and_deduped(self):
        out = (
            "matched: 0\nupdated: 0\ndeleted: 0\nskipped: 0\nadded: 0\nremoved: 0\nfound: 0\nprocessed: 0\nmigrated: 0"
        )
        hits = _detect_quiet_zero_patterns(out)
        assert len(hits) == 8  # cap


class TestShellExecQuietZeroAdvisory:
    async def test_zero_count_output_gets_advisory(self):
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "echo 'sync finished (matched: 0)'",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        assert result.data.get("quiet_zero_patterns") == ["matched: 0"]
        assert "目标可能未达成" in result.summary

    async def test_substantive_output_no_advisory(self):
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "echo 'matched: 42 records'",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        assert "quiet_zero_patterns" not in result.data
        assert "目标可能未达成" not in result.summary

    async def test_failed_run_not_advised(self):
        # Advisory is a success-path claim; a failed run already reports
        # failure visibly.
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "echo 'matched: 0' && exit 1",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.FAILED
        assert "quiet_zero_patterns" not in result.data
        assert "目标可能未达成" not in result.summary

    async def test_empty_stdout_not_advised(self):
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "true",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        assert "quiet_zero_patterns" not in result.data

    async def test_advisory_combines_with_async_patterns(self):
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "echo '0 items matched' &",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        assert result.data.get("async_patterns") == ["background_terminator"]
        assert result.data.get("quiet_zero_patterns") == ["0 items"]
        assert "不代表动作完成" in result.summary
        assert "目标可能未达成" in result.summary
