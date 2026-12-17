---
doc_id: fusion-cowork/cowork-dispatch-827-design
product: fusion-cowork
class: platform
entry: developer
doc_type: guide
title: Issue #827 cowork.dispatch generic workflow registry design spec
audience: maintainers
status: stable
version: 0.5.185
updated: 2026-12-17
owner: @dahai80
source_of_truth:
  - docs/superpowers/specs/2026-12-17-cowork-dispatch-827-design.md
issue: 827
---

# Issue #827 — generic cowork.dispatch with workflow_id registry

fusion-console P0-1 and fusion-site v1.1 P0 both require dispatching multi-step
work through cowork by stable `workflow_id` instead of embedding planners
upstream. Issue #823 shipped the first registered workflow
(`office_research_deck`); this spec defines the generic surface.

## Requirements

1. **Registry** — builtin workflows registered at runtime startup, each with a
   stable `workflow_id` string. First batch:
   - `office_research_deck` (#823, exists)
   - `multi_step_research` (generic multi-step research, no deck compile)
   - `agent_team_dispatch` (chat-side create_team → lead_start chain via
     agent-studio `team_call`)
2. **Dispatch** — `cowork.dispatch {workflow_id, params, trace_context} →
   {run_id, status, events_url}`. Background execution, immediate return.
3. **Status** — `cowork.run.status {run_id}` returns run status plus the deck
   `JobState` (13 states) current state when the run is a deck workflow.
4. **trace_context passthrough** — `{work_item_id, dispatch_id, brain_mode}`
   from dispatch reaches downstream consumers: persisted on the run record,
   forwarded to agent-studio through `team_call` task payloads.
5. **Fail visible** — unregistered `workflow_id` returns an explicit
   `unknown_workflow` error on both HTTP and Desk RPC surfaces. No silent
   fallback.

## Rulings

- R1: dispatch core lives in the web plane. `POST /api/dispatch` reuses the
  `POST /api/runs` start path and returns `events_url`
  (`{web_base}/api/runs/{run_id}/events`). The Desk RPC gains
  `cowork.workflows.list` / `cowork.dispatch` / `cowork.run.status` backed by
  its own engine plus `RunRegistry`; the two surfaces are independent
  processes, each self-consistent.
- R2: the workflow registry is the builtin template list in
  `TemplateManager` (single source, already drives `template_to_workflow`).
  `cowork.workflows.list` returns builtin templates that carry a `workflow`
  body — templates without one are not dispatchable and are excluded.
- R3: `trace_context` is stored verbatim on the run record (new field,
  default `{}`), echoed by run detail and `cowork.run.status`, and merged
  into `team_call` `teams.add_task` payloads as `trace_context` (upstream
  may ignore unknown fields; cowork's contract is to send it).
- R4: web_base for `events_url` comes from `FUSION_COWORK_WEB_URL`
  (default `http://127.0.0.1:11461`).
- R5: dispatch params flow through the existing template param machinery
  (`${param.*}` substitution, `params_missing` 400 when placeholders remain),
  same as `POST /api/runs`.

## Review rulings (post-implementation)

- Desk `cowork.dispatch` returns `status_method: "cowork.run.status"` instead of `events_url`: the desk process owns its own RunRegistry, so the web plane SSE endpoint would never emit frames for a desk-local run — a dead URL is a silent lie. Desk consumers poll. HTTP `/api/dispatch` (web plane, the site/console path) keeps a live `events_url` for the same-run SSE stream.
- `trace_context` is capped at 8KB serialized (400 beyond); the body-level value is authoritative for both the run record and `${param.trace_context}` substitution; `params.trace_context` must also be a dict.
- First-batch templates declare required params without empty-string defaults (`query`, `team`, `member`, `task_title`) so a dispatch missing them fails 400 `params_missing` at dispatch time instead of failing mid-run.
- Desk `cowork.run.status` sees only desk-dispatched runs (registry is process-local, R1); `deck_state` is read from `FUSION_COWORK_WEB_DIR/deck_states` with a prefix-filtered scan (glob-metachar run_id cannot read another run's state files).
- Desk dispatch accepts a caller `trace_id` RPC param; the HTTP route takes `x-trace-id` headers — different transports, documented asymmetry.

## Acceptance criteria (from the issue)

- Startup → `cowork.workflows.list` returns at least the three workflow_ids.
- `cowork.dispatch {workflow_id: "multi_step_research"}` returns `run_id`
  and SSE events flow on `events_url`.
- agent-studio-bound `team_call` payloads carry the dispatch `trace_context`.
- Unknown workflow_id → explicit `unknown_workflow` error code.
