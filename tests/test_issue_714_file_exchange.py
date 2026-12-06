import asyncio

import pytest

from fusion_cowork.engine.file_exchange import FileExchangeMailbox, parse_message
from fusion_cowork.engine.node import NodeRegistry, NodeStatus
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine


def test_post_list_read_roundtrip(tmp_path):
    mb = FileExchangeMailbox(tmp_path / "exchange")
    p1 = mb.post(sender="cowork", kind="task", body="do the thing", run_id="run1")
    p2 = mb.post(sender="foreign-agent", kind="reply", body="done: 42", in_reply_to=p1["message_id"])
    msgs = mb.list_messages()
    assert [m["message_id"] for m in msgs] == [p1["message_id"], p2["message_id"]]
    read = mb.read(p2["message_id"])
    assert read["sender"] == "foreign-agent"
    assert read["in_reply_to"] == p1["message_id"]
    assert "done: 42" in read["body"]
    filtered = mb.list_messages(kind="reply", in_reply_to=p1["message_id"])
    assert len(filtered) == 1 and filtered[0]["message_id"] == p2["message_id"]


def test_correlation_filter_excludes_other_replies(tmp_path):
    mb = FileExchangeMailbox(tmp_path / "exchange")
    t1 = mb.post(sender="cowork", kind="task", body="task one")
    t2 = mb.post(sender="cowork", kind="task", body="task two")
    mb.post(sender="a", kind="reply", body="r1", in_reply_to=t1["message_id"])
    mb.post(sender="a", kind="reply", body="r2", in_reply_to=t2["message_id"])
    assert len(mb.list_messages(kind="reply", in_reply_to=t2["message_id"])) == 1


def test_malformed_file_skipped(tmp_path):
    mb = FileExchangeMailbox(tmp_path / "exchange")
    (tmp_path / "exchange" / "garbage.md").write_text("no frontmatter here", encoding="utf-8")
    mb.post(sender="cowork", kind="note", body="hello")
    assert len(mb.list_messages()) == 1
    assert parse_message(tmp_path / "exchange" / "garbage.md") is None


def _import_exchange_node():
    import fusion_cowork.nodes.tools.exchange_node  # noqa: F401


@pytest.mark.asyncio
async def test_e2e_foreign_agent_completes_task(tmp_path):
    # A foreign agent (different vendor/runtime, no shared memory) joins ONLY via
    # Tier 1: watches the exchange directory, reads the task file, writes a reply.
    _import_exchange_node()
    exchange_dir = tmp_path / "exchange"
    from fusion_cowork.nodes.tools.exchange_node import ExchangeTaskNode

    node = ExchangeTaskNode(node_id="x1")
    node.config.params = {
        "exchange_dir": str(exchange_dir),
        "task_body": "translate README to zh",
        "timeout_s": 10,
        "poll_interval": 0.05,
    }

    async def foreign_agent():
        # Tier-1 participant: pure file inspection, no cowork imports in the loop body
        mb = FileExchangeMailbox(exchange_dir)
        while True:
            tasks = [
                m
                for m in mb.list_messages(kind="task")
                if not mb.list_messages(kind="reply", in_reply_to=m["message_id"])
            ]
            if tasks:
                mb.post(sender="codex-foreign", kind="reply", body="translated ok", in_reply_to=tasks[0]["message_id"])
                return
            await asyncio.sleep(0.02)

    agent_task = asyncio.create_task(foreign_agent())
    result = await node.execute({})
    await agent_task
    assert result.status == NodeStatus.SUCCESS
    assert result.data["reply_sender"] == "codex-foreign"
    assert "translated ok" in result.data["reply_body"]
    assert result.data["task_id"].startswith("msg_")


@pytest.mark.asyncio
async def test_timeout_fails_visibly(tmp_path):
    _import_exchange_node()
    from fusion_cowork.nodes.tools.exchange_node import ExchangeTaskNode

    node = ExchangeTaskNode(node_id="x1")
    node.config.params = {
        "exchange_dir": str(tmp_path / "exchange"),
        "task_body": "nobody will answer",
        "timeout_s": 0.2,
        "poll_interval": 0.05,
    }
    result = await node.execute({})
    assert result.status == NodeStatus.FAILED
    assert "no reply reply for task" in result.error


@pytest.mark.asyncio
async def test_workflow_end_to_end(tmp_path):
    _import_exchange_node()
    NodeRegistry._registry.pop("exchange_task", None)
    import fusion_cowork.nodes.tools.exchange_node as mod

    NodeRegistry.register(mod.ExchangeTaskNode, force=True)
    exchange_dir = tmp_path / "exchange"
    wf = Workflow(name="wf714")
    node = mod.ExchangeTaskNode(node_id="x1")
    node.config.params = {
        "exchange_dir": str(exchange_dir),
        "task_body": "write spec",
        "timeout_s": 10,
        "poll_interval": 0.05,
    }
    wf.add_node(node)

    async def foreign_agent():
        mb = FileExchangeMailbox(exchange_dir)
        while True:
            tasks = [
                m
                for m in mb.list_messages(kind="task")
                if not mb.list_messages(kind="reply", in_reply_to=m["message_id"])
            ]
            if tasks:
                mb.post(sender="claude-foreign", kind="reply", body="spec written", in_reply_to=tasks[0]["message_id"])
                return
            await asyncio.sleep(0.02)

    engine = WorkflowEngine()
    agent_task = asyncio.create_task(foreign_agent())
    exec_result = await engine.execute(wf, initial_input={})
    await agent_task
    assert exec_result.status.name == "SUCCESS"
    assert "spec written" in exec_result.steps[-1].output_data["reply_body"]
