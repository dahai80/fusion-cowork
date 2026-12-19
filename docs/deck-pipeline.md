---
doc_id: fusion-cowork/guide
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "智能 Office 演示文稿流水线", en: "Intelligent Office Deck Pipeline"}
audience: engineer
status: draft
version: 0.5.185
updated: 2026-12-16
owner: "@dahai"
source_of_truth:
  - docs/deck-pipeline.md
  - fusion_cowork/deck_pipeline/
---

# Intelligent Office Deck Pipeline

Issue #800 adds the cowork-owned deck orchestration state machine. It coordinates
fusion-office, fusion-agent-studio, and fusion-harness through injected `Protocol`
ports; the package itself makes no network calls and is fully testable offline.

## Modules

- `state.py`: canonical fusion-contracts models plus narrow cowork runtime fields
  for trace propagation, human gates, persistent wall-clock accounting, and the
  retained high-water AST. Shared enums, budgets, gates, and delivery contracts
  come directly from `fusion-contracts`.
- `ports.py`: `OfficeMCPPort`, `AgentStudioPort`, `HarnessGatePort`, and
  `StateStorePort`. Every external call receives `job_id` for trace propagation.
- `orchestrator.py`: asynchronous single-step dispatcher. It persists a deep-copy
  snapshot after every transition and supports direct authoring or deep research.
- `adapters/`: production office HTTP, fusion-mlx model, local harness gate, and
  run-state persistence adapters.
- `nodes/deck/`: registered DAG nodes that execute bounded groups of state
  transitions while retaining the shared state machine and artifact delivery.

## Fusion-Site Dispatch

Issue #823 registers the `office_research_deck` template and seeds the same
workflow ID at web startup. A fusion-site dispatch creates a normal cowork run:

```http
POST /api/runs
Authorization: Bearer <cowork-api-key>
x-trace-id: site.Trace_123

{
  "workflow_id": "office_research_deck",
  "params": {
    "task_title": "Research evidence deck",
    "task_prompt": "Research the topic and create a PPT",
    "gates_human": true
  },
  "source": "fusion-site-office"
}
```

The endpoint returns HTTP 202 with a real `run_id` and `trace_id`. When human
gates are enabled, approve `gate_research`, `gate_static`, and `gate_visual`
through the existing pending-permissions API. Direct authoring skips only the
research phase and its gate. The token budget persists across all DAG nodes.
The wall-clock budget counts cumulative active processing across nodes, including
triage, but excludes time spent queued between nodes or waiting for HITL approval
(#872). Each node logs its folded `active_wall_sec` total for production diagnosis.

After completion, list `GET /api/runs/{run_id}/artifacts` and download the PPTX
through its artifact-content URL. A safe failure produces Markdown diagnostics
and leaves the run failed rather than reporting a nonexistent presentation as
delivered.

## Quality Loop

The deep-research route runs research, incremental gap retrieval, chunked AST
planning, compilation, static validation, preview rendering, and visual review.
Direct authoring starts at AST planning and skips research.

Patches target only dirty slides. Visual patches can request affected previews in
the same office call. Rendering finishes before visual QA starts, keeping
LibreOffice and local VLM work serial.

## Degradation and Rollback

- **L1**: repeated slide defects produce `FORCE_L1_SIMPLIFY` patch instructions:
  split dense slides or replace complex flows with safe layouts.
- **L2**: preview rendering retries at 150 then 96 DPI. Persistent renderer or VLM
  outages deliver the statically validated artifact with a disclosure flag.
- **L3**: retry, oscillation, marginal-gain, token, or wall-clock limits stop the
  loop. Delivery selects the high-water revision, not necessarily the latest one.
- **L4**: compiler or AST planning failure returns `FAILED_SAFE` with a Markdown
  dossier, citations, and slide outline.

A revision conflict refreshes the expected revision and manifest before replaying
the patch. High-water promotion requires a higher composite score, or an equal
score with fewer warnings.

## Test

```bash
python -m pytest tests/test_issue_800_deck_pipeline.py -q
```

The suite covers happy paths, per-step persistence, trace propagation, research
merging, revision conflicts, L1 instructions, HWM rollback, renderer retry and
bypass, compiler fallback, and token-budget termination.
