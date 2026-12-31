---
doc_id: fusion-cowork/guide/claude
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "Claude Code 仓库工作指引", en: "Claude Code repository guidance"}
audience: engineer
status: draft
version: 0.5.179
updated: 2026-12-13
owner: "@dahai"
source_of_truth:
  - CLAUDE.md
---

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Fusion-Cowork ("Desk") is a local-first, zero-code desktop automation platform — part of the Fusion-MLX Apple Silicon local-AI ecosystem. Python 3.11+ (CI matrix: 3.11–3.13 on ubuntu + macos), async-first, Apache-2.0. Current version 0.5.179 — **lives in BOTH `pyproject.toml` and `fusion_cowork/__init__.py`; keep them in sync** (releases are `chore: release vX.Y.Z` commits).

Ecosystem positioning: **Studio builds workflows, Desk (this repo) runs them, Code writes capabilities, KB stores knowledge, Hub manages models.** Desk is the runtime: DAG workflow engine + collaboration space + web operator console + ecosystem bridges.

## Mandatory Engineering Rules (from AGENTS.md — binding for this repo)

- **Issue workflow**: implementation is driven by GitHub issues on `dahai80/fusion-cowork`; after local verification, hand over with `gh issue comment <NUM> --repo dahai80/fusion-cowork --body "..."`. You may create cross-repo issues for any `dahai80/fusion-*` repo, but each must state source repo, interface contract, and blocking relation — and the parent issue MUST get a comment with the new issue number.
- **Port rules**: single source of truth is `~/fusion/architecture/port-registry.yaml` — register BEFORE binding. Ranges: `11400-11499` fusion-* services, `11500-11599` business apps, `11600-11699` throwaway demos. Bind `127.0.0.1` by default; `0.0.0.0` needs a documented reason. After port changes run `python scripts/check-ports.py` until PASS.
- **Process titles**: every long-running process sets its title to `fusion-<product> [role] [:port]` via `setproctitle` (try/except fallback — never `exec -a`; macOS Python.app overwrites argv[0]). A bare `python` in `ps` is a defect (see `test_issue_203_process_title.py`).
- **New service checklist**: port registered + check-ports PASS; process title at every serve entrypoint; `start.sh` start/stop/restart/status; supervisor manifest entry if long-running; health endpoint returns 200 only when functionally ready.
- Known ports in this repo: DeskRPC UDS `/tmp/fusion-cowork.sock`, web serve `:11461`, MCP HTTP `:11438`, fusion-gateway `:11432`, fusion-rag `:11436`, agent-studio `:11442`.

## Common Commands

```bash
# Setup — use the monorepo ROOT venv (../.venv relative to repo);
# start.sh prefers it; a stale local .venv historically broke /rpc plugins.*
source ../.venv/bin/activate   # fall back to .venv/bin/activate in standalone deploys
pip install -e ".[dev]"        # = test+web+plugins+cloud (office extra: openpyxl/python-pptx)

# Test (3979 tests, 298 files; pytest-asyncio asyncio_mode=auto)
python -m pytest tests/ -q                                  # everything (slow)
python -m pytest tests/test_engine.py -q                    # one file
python -m pytest tests/test_engine.py::TestTypeCoercion -v  # one class
python -m pytest tests/ -m "not slow and not chaos and not postgres"  # CI default set
python -m pytest tests/ -m postgres        # Postgres backend (needs FUSION_PG_DSN)
python -m pytest tests/ -m "slow or chaos" # load/E2E/chaos
# Ubuntu uses pytest-split: --splits 3 --group N. macOS runs the same selection unsharded.

# Lint — ruff is PINNED in CI (0.16.3); format check also enforced
ruff check fusion_cowork/ tests/
ruff format --check fusion_cowork/ tests/
python scripts/check_claims.py   # CLAIM lint (see Key Patterns)

# Orchestration-quality benchmark — CI GATE: must score 100/100 or the run fails
fusion-cowork benchmark orchestration

# Web frontend (web/ — bun, not npm)
cd web && bun install --frozen-lockfile
bun run lint && bun run test && bun run typecheck && bun run build

# Service lifecycle (manages the web plane too, default ON)
./start.sh start|stop|restart|status|log|doctor|clean
# FUSION_COWORK_START_WEB=0 opts out; service default concurrency = 4 (issue #189)

# CLI (fusion_cowork/cli.py, ~3700 lines, ~25 groups)
fusion-cowork template list|run
fusion-cowork web serve               # REST API + SPA :11461
fusion-cowork mcp serve               # MCP stdio + HTTP :11438
fusion-cowork desk serve              # DeskRPC JSON-RPC over UDS
fusion-cowork agent-loop …            # conversational decision loop
fusion-cowork research … / review …   # deep research / ultra review
fusion-cowork team … / collab … / space …
fusion-cowork worktree … / lsp … / push …
fusion-cowork benchmark orchestration
```

### CI (`.github/workflows/ci.yml`)

Push/PR to `main`; docs-only changes skip heavy jobs (dorny/paths-filter; `concurrency` cancels superseded runs, issue #429). Jobs: **lint** (ruff pinned + format check + CLAIM lint), **test-sqlite** (Python 3.11/3.12/3.13, three Ubuntu shards and one full macOS run per version), **coverage** (single leg, `--cov-fail-under=50`), **test-postgres** (postgres:16 service), **test-slow** (slow+chaos), **web** (bun lint/test/typecheck/build), **security** (pip-audit, high/critical fails), **benchmark-orchestration** (score gate = 100). All green required before merge.

## Architecture

### Layered Design

1. **UI Layer** — CLI (`cli.py` ~25 click groups), Web/FastAPI (`server/web_api.py` :11461 + `web/` SPA), macOS .app (Swift WKWebView `browser/`), mobile/remote takeover (`WS /ws/takeover/{run_id}`)
2. **Workflow Engine** (`engine/`) — DAG: topological sort → **ready-set wave execution** (nodes whose predecessors are done run in parallel within a wave; `concurrency=1` serial, service default 4 — issue #189, tagged `CLAIM: verified by tests/test_engine.py` in `engine/workflow.py`) → type-coerced node execution → data passing. HITL pause gates, run persistence, checkpoints.
3. **AI Capability** (`ai/`) — `FusionMLXClient` (gateway :11432), `KBClient` (fusion-rag :11436), `NLWorkflowGenerator` (NL → workflow via node aliases)
4. **Collaboration Space** (`space/`) — multi-agent workspace: agents/artifacts/chat(SSE)/knowledge/members/permissions, aiosqlite (or asyncpg) store
5. **Orchestrator** (`orchestrator/`) — multi-agent runtime: roles, executors (Node/Workflow/MLX/Shell/Coordinator), message bus, schema-validated planner with violation-correction retry, trajectory writer
6. **System Capability** (`nodes/`) — macOS nodes via AppleScript, CDP browser control, office IO, ops

### Engine (`fusion_cowork/engine/`) — the load-bearing files

- **`workflow.py`** — `Workflow` (DAG container, cycle detection, `Edge.from_dict` raises readable ValueError), `WorkflowEngine` (async executor: wave concurrency, pause/resume checkpoints, cancel, run directives `set_params`/`insert_node`/`skip_remaining`, per-run log lines `[<run_id>] …` greppable, run-level review + artifacts). Carries `# CLAIM: verified by tests/...` tags enforced by the CLAIM lint (min 2).
- **HITL approvals** — default ON (issue #187: pause-on-pending unless `FUSION_COWORK_HITL_PAUSE=0/false/off/no`; bounded wait `FUSION_COWORK_HITL_TIMEOUT` default 1800s → auto-deny + `hitl_timeout` hook, never silently proceeds; terminal status `COMPLETED_WITH_DENIALS`; approve-once grants #187; reject-once #216). **`tests/conftest.py` pins `FUSION_COWORK_HITL_PAUSE=0` suite-wide** — HITL tests delenv to exercise default-ON; same pattern pins `FUSION_COWORK_RUN_WORKSPACE=0` (#776).
- **`permission.py` / `permission_manager.py`** — 15-action matrix, CONFIRM default level, `HIGH_RISK_NODES` (~30 nodes) delegates to fusion-guard via UDS (`security/guard.py`) when `FUSION_GUARD_ENABLED=1` + socket present (fail-closed); otherwise local rules + `confirm_guard`. Rules persist across restarts; approval diff blocks with partial accept (#142).
- **Kernel shims** — `hooks.py`/`permission.py`/`funnels.py`/`compactor.py` route to **fusion-harness** (PyPI, required at import — `engine/_harness_guard.py` gives an actionable hint; no fallback copies since #190/#196).
- **Resilience/recovery** — `run_persistence.py` (durable run state, restart-retryable runs #726), `kernel_checkpoint.py`, `kernel_gates.py`, `run_gate.py`, `retry_advisory.py` (jitter + non-retryable classes #716), `step_failure_class.py`, `failure_taxonomy.py`, `attribution_record.py` (deterministic failure attribution from receipts #742), `effect_journal.py`, `approval_journal.py`, `file_exchange.py` (file-first cross-engine collaboration protocol #714), `multi_repo.py`, `triggers.py`, `outbox.py`, `event_bus.py`, `lifecycle.py` (LifecycleBus, `FUSION_COWORK_LIFECYCLE_DIR` JSONL).
- **Other** — `scheduler.py` (APScheduler cron), `enhanced_scheduler.py`, `optimizer.py`, `ast_diff.py` (text diff blocks + partial accept), `executors.py` (issue #189 node executors), `session.py`, `events.py` (EventEmitter → SSE + lifecycle bus), `evidence.py`, `diversity.py`, `report_grounding.py`, `rollback.py` (#775 file-effect journal + `POST /api/runs/{id}/rollback`), `workspace.py` (#776 per-run workspace dir: `FUSION_COWORK_RUN_WORKSPACE=0` opt-out, nodes opt in via `current_workspace()`, web Files routes, retention via `start.sh clean`).

### Node System (`fusion_cowork/nodes/`)

~107 node classes via `@register_node` in 10 subpackages. Nodes self-register at import; **`nodes/__init__.py::import_all_nodes()` imports all modules and MUST be called by any server that lists/executes nodes** (`DeskRPCServer.start()`, `desk rpc`).

| Subpackage | Contents |
|---|---|
| `tools/` | ShellExec, PythonREPL, WebSearch, FetchURL, ApplyEdit, HttpRequestNode (#206), ExchangeNode (file-exchange) |
| `macos/` | Desktop/Downloads organizers, File* ops, ScreenCapture, Clipboard, Notification, AppLifecycle, OCR, Mouse/Keyboard, ComputerUseLoop |
| `browser/` | WKWebView BrowserOpen/Extract/Automate, CDP nodes (Navigate/Snapshot/Click/Fill/Screenshot/Evaluate/…), ManagedBrowserNode (#153), FusionBrowserNode (#162) |
| `ai/` | AIClassify/AISummarize/AIGenerateName + PromptEvolution + PromptEvolutionLoop (multi-round, root-cause memory) |
| `logic/` | Filter, Loop, Merge |
| `io/` | FileInput/Output, XlsxWrite (#151), PptxWrite (#152), Deliverables |
| `office/` | fusion-office client nodes (#614 Agentic Office): OfficeSpreadsheet/Document/Slides/Artifact against office-api :11492 with outcome reporting |
| `ecosystem/` | TrainerNode (fusion-trainer), Memory nodes (fusion-memory), StudioRunNode (#133), MCPClientNode (#185) + mcp_stdio, SubWorkflow, TeamNode, FanoutNode, LadderNode, DecisionGateNode, DesigmaNode |
| `demand/` | demand-engine nodes (lead pipeline) |
| `ops/` | Demo, Deploy, Match, Verify, ops nodes |

Key patterns: **lazy import** (`__init__.py` `__getattr__` + `_LAZY_IMPORTS` ~216 entries); **`NODE_NAME_ALIASES`** Chinese names → node names (used by NLWorkflowGenerator); **type coercion** `_coerce_int/bool/number/array` auto-applied by `NodeRegistry.create()` for LLM string params; `NodeRegistry.snapshot()/restore()` for fixture isolation (#730).

### Newer Subsystems (post-0.5.5x — know these before proposing designs)

- **Demand engine** (`demand/`, issues #585-#588, #766s) — unified lead pipeline: IMAP poll adapters → `normalize_lead` → pure-code scoring match (**no LLM in match — Rule 5**) → dual draft → execution leg for direct leads (#763). Hardened: score ratio, relaunch path, durable credentials. Nodes in `nodes/demand/`, UI `DemandPage`.
- **Mailbox agent** (`mailbox/`, issue #546) — observe-only IMAP agent: poll → dedupe (message-id) → classify → route-record → daily digest. Opt-in `FUSION_MAILBOX_ENABLED=1`; **zero outbound mail except the digest to the owner**; last UID persisted for crash recovery. Consumers: `test_issue_190_mailbox_consumers.py`.
- **Agent Loop** (`agent_loop/loop.py`) — conversational autonomous loop: LLM decides one step (`RUN_NODE`/`REPLY`/`ASK`/`DONE`, plus `PLAN` #774 plan-first gate — `FUSION_COWORK_AGENT_PLAN=1`, `continue_after_plan(approved, steps)`, `AUTOPLAN` bypass; `SPAWN` #777 parallel node tasks — `FUSION_COWORK_AGENT_SPAWN_CAP` default 4, plan-gated; `USE_BROWSER` #780 CDP snapshot→act loop with auto page-state observation), executes via NodeRegistry, feeds observation back; cross-run memory via fusion-memory (#778, `FUSION_COWORK_AGENT_MEMORY=1` double-gated with `FUSION_MEMORY_API_KEY`, silent degradation); mid-run supplement injection; degraded mode when LLM unavailable. CLI group `agent-loop`.
- **Capabilities marketplace** (`capabilities/`) — catalog/gate/store + OAuth; UI `CapabilitiesPage`.
- **Review / Research** (`review/ultra_review.py`, `research/deep_research.py`) — CLI groups + web surfaces.
- **Work items** (`server/work_items.py`, #738/#745) — requirement-level items spanning runs with acceptance write-back; UI `WorkItemsPage`.
- **Flywheel** — trajectory → distillation: flywheel trace emitted at run terminal (#749; v2 adds messages-side + egress-node taint #754), distillation pool admission gate (provenance + fault flags #727), attribution records routed to the review surface (#751), SIM-style root-cause summary from prompt-evolution (#746).
- **Run quality** — three-way terminal classification `terminal_class` + aggregation (#720), per-turn descriptive run-state notes (#722), run labels (#207), run inputs (#209), budget stop-rule serialized with run state (#744), `claude_dispatch` real cost metering (total_cost_usd → spend rollup #724) with env token-budget override (#769), pre-run spend estimate (`engine/spend_estimate.py` #779: honest history-based estimator, `POST /api/ai/estimate-spend`, `estimable=false` with reason when no history/price).
- **Unified Ask/Delegate** (#761) — cowork-vs-studio intent router on one surface; shell three-tier manifest entries (tier + landmark, #759).

### Server / IPC (`fusion_cowork/server/`)

- **`desk_rpc.py`** — JSON-RPC 2.0 over UDS `/tmp/fusion-cowork.sock`, ~114 `desk.*` methods (nodes, session, space.*, module, notification, permission incl. `confirm_guard`, events, mlx, agent, work_items, workflow_assets). `start()` calls `import_all_nodes()`.
- **`web_api.py`** — FastAPI on :11461: workflow-def CRUD, async run registry, SSE run events, HITL approval cards, models/skills/templates/scheduler/admin/extensions/notifications/search APIs, demand + capabilities + work-items + governance surfaces. Auth: static env key + gateway-issued `fm-` module key (24h grace, #168). Frontend `web/src/sdk.ts::apiBase()` derives the `/shell/<id>` module prefix — one build serves standalone and shell-embedded topologies.
- **`shell_registry.py`** — registers `web/manifest.json` with fusion-gateway; heartbeat POSTs the manifest each beat (on-disk edits converge without restart); gateway-issued keys persisted to `~/.fusion-cowork/web_module_key` (0600).
- **MCP** — `mcp_server.py` (stdio + :11438), `mcp_http.py` streamable HTTP (spec 2025-03-26), `mcp_gateway.py`/`mcp_transport.py`.
- **`rpc_bridge.py`** — `/rpc` host delegating `plugins/*` to fusion-plugins-ecosystem (degrades -32601/-32603 when absent).
- Also: `remote.py` (remote control + TLS + session attach), `sync.py` (cross-device, `FUSION_COWORK_CROSS_SYNC=1`), `collab_ws.py`, `push.py`, `email_notify.py`, `intake.py`, `github_wizard.py`, `work_items.py`, `workflow_assets.py`.

### Other Modules

- **`space/`** — aiosqlite store (12+ tables, tenant_id columns), `api.py` SSE chat, `chat.py` routes LLM calls through `LLMFunnel` + 9000-token `Compactor` (#111)
- **`orchestrator/`** — audited hardening: planner schema validation + violation-correction retry, heartbeats, milestone gates, resource locks, honest terminal states
- **`tenant.py` + `auth/` + `db/`** — multi-tenant SaaS: `TenantPrincipal` contextvar, JWT (fusion-identity issuer, `FUSION_IDENTITY_ENABLED`), MigrationRunner, Postgres RLS (14 tables), BackupManager
- **`observability/`** — trace contextvar, OTel metrics/tracing, health checks, structlog JSON logger
- **`security/`** — rate limit, Fernet at-rest encryption, tamper-evident audit chain, circuit breaker, tenant quotas, guard client
- **`plugins/`** — PluginLoader, out-of-process sandbox (rlimit + timeout) for `sandbox=true` packages, Ed25519 manifest signing, persistent registry
- **`skills/` + `skills/packages.py`** — skill registry + **shared cross-product SKILL.md format** (#167: JSON-Schema params, allowed-tools, hyphen aliases; spec `docs/skill-packages.md`; `FUSION_COWORK_SKILLS_DIRS` colon-separated shared install dirs)
- **`n8n_import/`**, `memory_bridge.py`, `fusion_browser.py`/`managed_browser.py`, `cluster_sync.py`, `distributed_state.py` (`FUSION_CLUSTER_ENABLED=1` opt-in), `code/lsp.py`, `delivery/`, `benchmark/` (incl. orchestration scenarios), `trajectory/` (recorder + flywheel), `templates/`, `report/`, `config_center.py`, `vendor/`

## Key Patterns & Conventions

- **Code style**: 4-space indent, **no docstrings** (module headers are `#` comments), always logging, line-length 120, ruff E/F/W/I/UP/B/SIM/RUF; `from __future__ import annotations` everywhere.
- **CLAIM lint** (`scripts/check_claims.py`, CI-blocking): capability claims in comments/docstrings must carry `# CLAIM: verified by tests/test_x.py` referencing a real test file; `engine/workflow.py` requires ≥2 tags. When you add headline engine behavior, add the tag + test.
- **Issue-numbered tests**: features land as `tests/test_issue_<n>_<slug>.py` with offline stubs (httpx `MockTransport`); registry state must be saved/restored around `NodeRegistry.clear()`.
- **Env-gated opt-ins default OFF** unless a flipped semantic was itself an issue (e.g. HITL pause default ON #187): guard, cluster, cross-sync, mailbox, identity. New behavior flags follow the same pattern — absent env = old behavior.
- **Doc frontmatter**: markdown docs carry YAML frontmatter (`doc_id`, `product`, `status`, `source_of_truth`); AGENTS.md/README/CLAUDE.md declare themselves source of truth.
- **Two-key auth**: `FUSION_CLIENT_KEY` = gateway client key, NOT the mlx backend key; 401 → check key source (issue #204 resolved via `fusion_core.config.client_key()`; admin key `FUSION_ADMIN_KEY` via `fusion_core.config.admin_key()`).
- **Docs to read first for a feature**: `docs/architecture.md`, `docs/engine-service-contract.md`, `docs/file-exchange-protocol.md`, `docs/skill-packages.md`, `docs/mailbox-agent.md`, `docs/run-recovery.md`, `docs/node-executors.md`, `docs/agent-loop-enablement.md` (Cowork-parity flags #774–#780), `docs/evolution-plan-2026-11.md`.
