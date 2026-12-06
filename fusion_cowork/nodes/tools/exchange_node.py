"""issue #714: file-first cross-engine collaboration node.

`exchange_task` posts a task message into a FileExchangeMailbox (Tier 1
contract — markdown + front-matter in a shared directory) and waits for a
reply correlated by in_reply_to. A foreign agent (different vendor/runtime,
no shared memory) joins by reading the directory and writing a reply file;
no notification channel is required for correctness. Timeout fails the node
visibly — never silently consumes an unanswered task.
"""

import asyncio
import logging
import os
from typing import Any, Dict

from fusion_cowork.engine.file_exchange import FileExchangeMailbox
from fusion_cowork.engine.node import (
    BaseNode,
    NodeCategory,
    NodeResult,
    NodeStatus,
    coerce_params,
    register_node,
)

logger = logging.getLogger(__name__)


@register_node
class ExchangeTaskNode(BaseNode):
    name = "exchange_task"
    display_name = "文件交换任务"  # i18n: user-facing
    category = NodeCategory.TOOL
    description = "Post a task to a file-exchange directory and wait for a correlated reply from any agent (Tier 1 file-first protocol)"  # i18n: user-facing

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "exchange_dir": {
                    "type": "string",
                    "description": "Shared exchange directory (default <workspace>/exchange)",
                },
                "task_body": {"type": "string", "description": "Markdown task body posted for the foreign agent"},
                "sender": {
                    "type": "string",
                    "description": "Sender id in the posted message",
                    "default": "cowork-engine",
                },
                "reply_kind": {"type": "string", "description": "Message kind to wait for", "default": "reply"},
                "timeout_s": {"type": "number", "description": "Wait budget for the reply", "default": 120},
                "poll_interval": {"type": "number", "description": "Directory poll interval seconds", "default": 0.5},
            },
            "required": ["task_body"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = coerce_params(self.config.params, self.get_params_schema())
        exchange_dir = str(inputs.get("exchange_dir") or params.get("exchange_dir") or "").strip()
        exchange_dir = str(params.get("exchange_dir") or "").strip()
        if not exchange_dir:
            root = os.environ.get("FUSION_COWORK_WORKSPACE_ROOT", "").strip()
            exchange_dir = os.path.join(root, "exchange") if root else os.path.join(os.getcwd(), "exchange")
        task_body = str(inputs.get("task_body") or params.get("task_body") or "").strip()
        if not task_body:
            return NodeResult(status=NodeStatus.FAILED, error="exchange_task: task_body is required")
        sender = str(inputs.get("sender") or params.get("sender") or "cowork-engine")
        reply_kind = str(inputs.get("reply_kind") or params.get("reply_kind") or "reply")
        timeout_s = float(inputs.get("timeout_s") or params.get("timeout_s") or 120.0)
        poll_interval = min(max(float(inputs.get("poll_interval") or params.get("poll_interval") or 0.5), 0.05), 10.0)

        mailbox = FileExchangeMailbox(exchange_dir)
        posted = mailbox.post(sender=sender, kind="task", body=task_body, run_id=str(inputs.get("run_id") or ""))
        task_id = posted["message_id"]
        logger.info(
            "exchange_task: posted %s to %s, waiting for kind=%s reply (timeout=%.1fs)",
            task_id,
            exchange_dir,
            reply_kind,
            timeout_s,
        )

        deadline = asyncio.get_event_loop().time() + timeout_s
        while True:
            replies = mailbox.list_messages(kind=reply_kind, in_reply_to=task_id)
            if replies:
                reply = replies[0]
                logger.info(
                    "exchange_task: reply %s from %s for task %s", reply.get("message_id"), reply.get("sender"), task_id
                )
                return NodeResult(
                    status=NodeStatus.SUCCESS,
                    data={
                        "task_id": task_id,
                        "reply_id": reply.get("message_id"),
                        "reply_sender": reply.get("sender"),
                        "reply_body": reply.get("body", ""),
                        "reply_path": reply.get("path"),
                    },
                    summary=f"文件交换任务完成 (reply from {reply.get('sender')})",  # i18n: user-facing
                )
            if asyncio.get_event_loop().time() >= deadline:
                err = (
                    f"exchange_task: no {reply_kind} reply for task {task_id} within {timeout_s:.1f}s "
                    f"(exchange_dir={exchange_dir})"
                )
                logger.warning(err)
                return NodeResult(status=NodeStatus.FAILED, error=err, data={"task_id": task_id})
            await asyncio.sleep(poll_interval)
