---
doc_id: fusion-cowork/guide/agent-loop-enablement
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "Agent Loop 能力启用指南", en: "Agent Loop capability enablement guide"}
audience: engineer
status: draft
version: 0.5.179
updated: 2026-12-13
owner: "@dahai"
source_of_truth:
  - docs/agent-loop-enablement.md
---

# Agent Loop Enablement Guide (issues #774/#775/#776/#777/#778/#779/#780)

`agent_loop` is the conversational entry into Desk: the LLM decides one step
per round (`RUN_NODE` / `SPAWN` / `USE_BROWSER` / `PLAN` / `REPLY` / `ASK` /
`DONE`) and executes it against the NodeRegistry. The Cowork-parity arc
(#774–#780) added a plan-first gate, parallel subtasks, a browser loop, and
per-run file/rollback/spend/memory surfaces. Every capability is env-gated —
**absent env = old behavior**, so upgrading is zero-risk and each flag below
turns on exactly one behavior.

## Run it

```bash
fusion-cowork agent-loop run "整理下载目录并汇报"      # single task
fusion-cowork agent-loop chat                          # interactive multi-turn
```

## Decision actions

| Action | What it does | Since |
|---|---|---|
| `RUN_NODE` | execute one NodeRegistry node, observation fed back | initial |
| `PLAN` | emit the full step plan; loop pauses for user approval | #774 |
| `SPAWN` | run N independent node tasks concurrently, labeled observations | #777 |
| `USE_BROWSER` | one browser verb via CDP nodes; mutating steps auto-attach the fresh a11y page snapshot (`page_state`) | #780 |
| `REPLY` / `ASK` / `DONE` | respond / clarify / finish (DONE writes the memory interaction) | initial |

## Feature flags (all default OFF unless noted)

| Env | Effect |
|---|---|
| `FUSION_COWORK_AGENT_PLAN=1` | plan-first: no node/spawn/browser execution before an approved plan; approve/modify/reject via `continue_after_plan()`; a stubborn model that never plans degrades open after 2 nudges (no deadlock) |
| `FUSION_COWORK_AGENT_AUTOPLAN=1` | with PLAN on: record the plan but never pause (unattended mode) |
| `FUSION_COWORK_AGENT_SPAWN_CAP` | SPAWN concurrency cap, default 4 (floor 1) |
| `FUSION_COWORK_AGENT_MEMORY=1` | cross-run memory — requires `FUSION_MEMORY_API_KEY` (double gate; bridge absent = off). Run-start top-k recall injected as a system message; DONE commits the interaction to fusion-memory |
| `FUSION_COWORK_RUN_WORKSPACE=0` | opts OUT of the per-run workspace dir (default ON; engine creates `~/.fusion-cowork/workspaces/<run_id>/` and `file_output` defaults into it) |
| `FUSION_COWORK_WORKSPACE_DIR` | workspace base override (then `FUSION_COWORK_WEB_DIR/workspaces`, then home) |
| `FUSION_COWORK_WORKSPACE_RETENTION_DAYS` | `start.sh clean` expiry, default 7 |
| `FUSION_COWORK_SPEND_USD_PER_MTOK` | USD per million tokens — set it and the run confirm card shows `≈$X`; unset = token estimate only, cost honestly unavailable |

## Safety semantics

- **Plan-first (#774)** is the batch-approval channel: with it on, every
  execution step (nodes, SPAWN tasks, browser verbs) is user-approved upfront
  via the plan card. Recommended default for interactive use:
  `FUSION_COWORK_AGENT_PLAN=1`.
- **HITL** still governs the workflow-engine path (default ON since #187);
  agent_loop executes nodes directly, so for high-risk nodes prefer plan mode.
  `cdp_*` nodes stay in `HIGH_RISK_NODES`.
- **Rollback (#775)**: file writes by `file_output` / `apply_edit` are
  journaled; `POST /api/runs/{id}/rollback` (or `desk.run.rollback`) restores
  in reverse order. Created files are removed only if still byte-identical —
  user edits are never clobbered; runs with no journal return 404
  `no_effects`.
- **Browser (#780)**: `USE_BROWSER` maps verbs onto the existing CDP nodes
  (`navigate/snapshot/click/fill/fill_form/screenshot`); it adds no capability
  beyond `RUN_NODE` — the value is the auto page-state observation loop.
- **Spend estimate (#779)**: `POST /api/ai/estimate-spend` never fabricates —
  no token history or no price returns `estimable=false` with a reason.

## Tests / conventions

- Suite-wide pins in `tests/conftest.py`: `FUSION_COWORK_HITL_PAUSE=0` (#187)
  and `FUSION_COWORK_RUN_WORKSPACE=0` (#776) — feature tests delenv to
  exercise default-ON.
- Per-issue suites: `tests/test_issue_774_agent_loop_plan.py`,
  `test_issue_775_file_rollback.py`, `test_issue_776_run_workspace.py`,
  `test_issue_777_agent_loop_spawn.py`, `test_issue_778_agent_loop_memory.py`,
  `test_issue_779_spend_estimate.py`, `test_issue_780_agent_loop_browser.py`.
- Web: `web/tests/runfiles782.test.ts`, `web/tests/spend782.test.ts`.
