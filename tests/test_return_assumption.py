# Return-assumption advisory tests (RECEIPT, arXiv 2611.01930): shell_exec
# commands that background themselves return exit 0 while the action may not
# be done — the node attaches async_patterns to result data and appends an
# advisory to the success summary. Advisory only: status never changes.

import pytest

from fusion_cowork.engine.node import NodeConfig, NodeRegistry, NodeStatus
from fusion_cowork.nodes import tools  # noqa: F401  # register tool nodes
from fusion_cowork.nodes.tools.tool_nodes import _detect_async_patterns


class TestDetectAsyncPatterns:
    def test_trailing_ampersand(self):
        assert _detect_async_patterns("sleep 5 &") == ["background_terminator"]

    def test_nohup_launcher(self):
        assert _detect_async_patterns("nohup python serve.py") == ["async_launcher"]

    def test_setsid_launcher(self):
        assert _detect_async_patterns("setsid python serve.py") == ["async_launcher"]

    def test_disown_token(self):
        assert _detect_async_patterns("python serve.py & disown") == [
            "background_terminator",
            "async_launcher",
        ]

    def test_quoted_ampersand_not_flagged(self):
        assert _detect_async_patterns('echo "wait & see"') == []

    def test_and_operator_not_flagged(self):
        assert _detect_async_patterns("mkdir d && cd d") == []

    def test_plain_command_not_flagged(self):
        assert _detect_async_patterns("ls -la") == []

    def test_unparseable_command_falls_back_to_split(self):
        assert _detect_async_patterns("echo 'unterminated") == []


class TestShellExecAdvisory:
    @pytest.mark.asyncio
    async def test_backgrounded_command_gets_advisory(self):
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "echo hi &",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        assert result.data.get("async_patterns") == ["background_terminator"]
        assert "不代表动作完成" in result.summary

    @pytest.mark.asyncio
    async def test_plain_command_no_advisory(self):
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "echo hi",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        assert "async_patterns" not in result.data
        assert "不代表动作完成" not in result.summary

    @pytest.mark.asyncio
    async def test_shell_false_path_never_flags(self):
        # shell=False rejects metachars (& included) before execution; a plain
        # command must not gain patterns even if the detector would match.
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "nohup echo hi",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": False,
                }
            ),
        )
        result = await node.execute({})
        assert "async_patterns" not in result.data

    @pytest.mark.asyncio
    async def test_failed_foreground_with_background_piece(self):
        # Advisory is a success-path claim ("exit 0 means spawned"); a failed
        # foreground run already reports failure, patterns stay in data only.
        # Note: "exit 1 &" alone SUCCEEDS with return_code 0 — the shell
        # backgrounds the exit and returns 0 — which is exactly the
        # return-assumption violation this advisory surfaces.
        node = NodeRegistry.create(
            "shell_exec",
            config=NodeConfig(
                params={
                    "command": "sleep 0.1 & exit 1",
                    "timeout": 5,
                    "capture_output": True,
                    "shell": True,
                }
            ),
        )
        result = await node.execute({})
        assert result.status == NodeStatus.FAILED
        assert "async_patterns" in result.data
        assert "不代表动作完成" not in result.summary
