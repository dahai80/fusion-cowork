---
doc_id: fusion-cowork/guide/durable-node-resume
product: fusion-cowork
class: platform
entry: service
doc_type: guide
title: {zh: "持久节点恢复", en: "Durable node resume"}
audience: engineer
status: draft
version: 0.5.190
updated: 2026-12-20
owner: "@dahai"
source_of_truth:
  - docs/durable-node-resume.md
---

# Durable Node Resume (issue #880)

Durable-execution contract for the DAG engine, modeled on DBOS/Temporal: on
restart, execution resumes from the last completed step, and a recorded
mismatch raises an explicit nondeterminism error instead of silent drift.

## What already exists (shipped before this issue)

- Per-node completion records persisted during the run (event-as-checkpoint,
  issue #191): `web_api.py` `_persist` → `RunStateStore.save` upserts the run
  row including the full `steps` array (`engine/run_persistence.py`).
- Mid-DAG resume: `WorkflowEngine.execute(resume_steps=...)` rebuilds
  `node_results`/`passed_data` from success steps and skips completed nodes
  (`engine/workflow.py`, HI-16 stale-snapshot guard drops unknown node ids).
- Crash recovery replays persisted steps (`recover_persisted`, issue #191);
  terminal-summary hydration for stage retry/rewind (issue #726).

## What this issue adds

1. **Deterministic replay order** — `Workflow.topological_sort()` is Kahn's
   FIFO, deterministic relative to the definition: the queue seeds from node
   insertion order and appends in edge order, so the same definition always
   sorts and replays identically (wave composition inherits the order).
   Deliberately not lexicographic — reordering execution by node id would
   change which branches run before a failing node (issue #676 stage-retry
   semantics depend on edge order).
2. **Input hash on step records** — every executed step records
   `input_hash` = sha256 over the canonical JSON of the node's resolved
   data-plane input (edge merge + `${step.*}` interpolation), computed at the
   deterministic point before hooks/execution mutate it. Persisted via the
   registry step dicts (`_step_dict`).
3. **Mismatch-on-replay error** — when a resumed run skips a node whose
   snapshot step carries an `input_hash`, the engine re-derives the input
   from the current definition + restored upstream outputs (excluding the
   node's own restored output) and compares hashes. A mismatch fails the
   run loudly (`resume nondeterminism: recorded input hash mismatch for node
   '<id>' ...`) instead of silently replaying a possibly stale recorded
   output. Start nodes (no upstream edges) skip verification — their input
   includes `initial_input`, which a replay does not re-derive reliably.
   Snapshot steps without a hash (legacy) skip unverified.

## Scope notes

- The hash covers the data plane (node inputs), not node config params
  directly; config edits surface as mismatches only when they change a
  node's resolved input or an upstream output. This detects the DBOS
  nondeterminism class (same snapshot + same definition must re-derive the
  same input), not arbitrary definition diffs.
- Hook/handler mutations of `input_data` are deliberately excluded: they are
  execution-time effects, not deterministic input derivation.
- Auto-resume after crash recovery stays out of scope (recovered runs start
  paused by design, issue #191).
