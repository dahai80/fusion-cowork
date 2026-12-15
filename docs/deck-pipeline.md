---
doc_id: fusion-cowork/guide
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "智能 Office 演示文稿流水线", en: "Intelligent Office Deck Pipeline"}
audience: engineer
status: draft
version: 0.5.183
updated: 2026-12-15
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

- `state.py`: Pydantic v2 `DeckJobState`, 13 job states, retry and token budgets,
  per-slide patch history, high-water revision metadata, and `DeliveryResult`.
- `ports.py`: `OfficeMCPPort`, `AgentStudioPort`, `HarnessGatePort`, and
  `StateStorePort`. Every external call receives `job_id` for trace propagation.
- `orchestrator.py`: asynchronous single-step dispatcher. It persists a deep-copy
  snapshot after every transition and supports direct authoring or deep research.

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
