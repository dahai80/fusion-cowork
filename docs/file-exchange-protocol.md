---
doc_id: fusion-cowork/guide/file-exchange-protocol
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "文件优先跨引擎协作协议", en: "File-first cross-engine collaboration protocol"}
audience: engineer
status: draft
version: 0.5.167
updated: 2026-12-06
owner: "@dahai"
source_of_truth:
  - docs/file-exchange-protocol.md
---

# File-First Cross-Engine Collaboration Protocol (issue #714)

Tier 1 contract that lets heterogeneous agents — different vendors, runtimes, and memory
spaces — collaborate inside a cowork workflow with **no shared runtime**. The shared file
tree is the coordination medium (tap, arXiv 2606.14445): correctness never depends on any
notification channel.

## Exchange directory

One directory per exchange, conventionally `<workspace>/exchange` (override per node via
`exchange_dir`). Contents: one markdown file per message, append-only naming

```
{seq:06d}_{sender}_{kind}_{message_id}.md
```

`seq` (6-digit zero-padded) keeps ordering stable; `message_id` is `msg_<hex12>`.
Writers must write to a temp file and `os.replace` into place (atomic publish).

## Message schema

```markdown
---
message_id: msg_<hex12>
sender: <engine-or-agent-id>
kind: task | reply | note
ts: <unix float>
in_reply_to: <message_id>   # optional; required for kind=reply
run_id: <execution_id>      # optional
---
<free-form markdown body>
```

Rules:

- `message_id`, `sender`, `kind` are required; a file missing any of them is malformed and
  skipped (never crashes readers).
- A `reply` correlates to its task via `in_reply_to`.
- `kind=note` is broadcast (no correlation).

## Participation tiers

- **Tier 1 (required, sufficient)**: poll the directory. A foreign agent that can read and
  write files participates fully: list messages, pick an unclaimed `task`, write a `reply`
  with `in_reply_to` set.
- **Tier 2 (optional)**: real-time notification (poll ping, UDS/HTTP). Purely a latency
  optimization — dropping it never breaks correctness.

## Workflow integration

`exchange_task` node (`fusion_cowork/nodes/tools/exchange_node.py`): posts a `task` message,
polls for a `reply` correlated by `in_reply_to`, bounded by `timeout_s`. Timeout fails the
node visibly — an unanswered task is never silently consumed. Reply body + metadata land in
the step output for downstream nodes.

Merging of side effects performed by participating agents is reconciled by the workflow's
effect journal (PR #708 receipts); agents working in separate git worktrees of the same repo
isolate file conflicts the same way.
