---
doc_id: deck-site-dispatch-823-design
product: fusion-cowork
status: draft
source_of_truth: docs/superpowers/specs/2026-12-16-deck-site-dispatch-823-design.md
issue: 823
---

# Issue #823 — Register `office_research_deck` workflow for fusion-site dispatch

## Intent

fusion-site's `POST /api/office/dispatch` (already merged) launches a heavy
research+report request as a cowork run of `workflow_id=office_research_deck`.
Today cowork has no such workflow id registered, so the dispatch returns 503
"heavy research pipeline not deployed yet". The DeckOrchestrator FSM landed
in #800 but it is not wired to any externally callable surface. This design
closes the gap end-to-end:

```
fusion-site Smart generate
  -> POST /api/office/dispatch        (site BFF, merged)
    -> POST /api/runs workflow_id=office_research_deck   (cowork, this design)
      -> DAG: triage -> research -> gate_research -> plan_compile
                       -> gate_static -> render_visual -> deliver
        (HITL inbox surfaces three approval cards when gates_human=true)
      -> PPTX bytes land in run artifacts
  <- 202 {run_id, status}
site polls GET /api/runs/{id} -> sees artifacts[].path (real PPTX file)
```

Success criteria (issue #823 acceptance):
- `POST /api/runs {workflow_id: "office_research_deck", params: {...}}`
  returns HTTP 202 with a real `run_id` and the run actually executes the
  DeckOrchestrator pipeline against real upstream services (fusion-office,
  fusion-agent-studio, fusion-harness).
- `gates_human=true` pauses at three gates (research/static/visual) and
  exposes them on `/api/permissions/pending`. Approving each resumes the run.
- Terminal run exposes a downloadable PPTX artifact on
  `GET /api/runs/{id}/artifacts` (bytes from fusion-office `/v1/decks/{id}/artifact`).
- Run record carries a stable `trace_id` that site can read back via
  `GET /api/runs/{id}` and correlate with its own dispatch log line.
- Restart during execution resumes from the last durable FSM state.

## Goals / Non-goals / Anti-goals

**Goals**
- Register `office_research_deck` as a real workflow id in `WorkflowDefStore`.
- Split the 13-state FSM into a node DAG so platform HITL, resume, SSE,
  approval inbox, artifact collection, and run persistence all apply.
- Provide production adapters for `OfficeMCPPort`, `AgentStudioPort`,
  `HarnessGatePort`, `StateStorePort`.
- Deliver real PPTX bytes as a run artifact.

**Non-goals**
- Redesigning the FSM state machine itself (the #800 contract stands).
- Modifying fusion-site, fusion-office, fusion-agent-studio, or
  fusion-harness source. Cross-repo gaps get upstream issues.
- A second run-state machine parallel to `RunRegistry`.

**Anti-goals (would fail even if technically working)**
- A "202 OK" path that does not actually execute DeckOrchestrator.
- Fake/stub adapters in the production code path.
- Bypassing platform HITL by implementing ad-hoc in-node blocking.
- Re-introducing `#800`'s fake-mode-only tests as proof of wiring.

## Constraints

- Only `fusion-cowork` source may change.
- HITL pause default ON, opt-out via `FUSION_COWORK_HITL_PAUSE=0` (issue #187).
- Existing `RunRegistry`, `_collect_artifacts`, `ApprovalGateNode`,
  `WorkflowDefStore`, `TemplateManager`, `_seed_template_workflows`, SSE,
  `EffectJournal`, `RunStateStore` MUST be reused — no parallel mechanisms.
- Code comments, log messages, errors, PR/issue text: English only.
- No new docstrings (repo rule). 4-space indent. Logging required.
- Real model loading in LLM-touching tests, model downloads via
  `HF_MIRROR=https://hf-mirror.com`.

## Approaches considered

**A. Multi-node DAG — split FSM into cowork nodes (CHOSEN)**
- Each FSM phase becomes a `BaseNode` subclass; three quality gates reuse
  `ApprovalGateNode` (already in `HIGH_RISK_NODES`, already wired to the
  approval inbox and signed-webhook callback path).
- Retry loops close inside a single node; node boundary = one attempt.
- `DeckJobState` serialized into `initial_input` / step output_data JSON
  so it flows across nodes without an out-of-band store round-trip.
- Pros: platform HITL, resume, SSE, approval cards, artifacts all free;
  matches existing `studio_run`, `approval_gate`, `sub_workflow` patterns.
- Cons: #800's in-process FSM `run()` loop is bypassed; per-state handlers
  are repackaged as node `execute()` methods (surgical — handlers already
  take/return state).

**B. Single-node wrapper — FSM runs inside one node**
- One `deck_orchestrator` node `await DeckOrchestrator.run(state)`.
- Human gates would need a custom in-node blocking call.
- Pros: smallest diff to #800.
- Cons: platform approval inbox does not see in-node blocking; three
  separate approval cards cannot be rendered; resume granularity collapses
  to "restart whole pipeline". Violates "no parallel mechanisms" rule.

**C. Dedicated `/api/deck/runs` route**
- Adds a sibling run system for decks.
- Cons: directly contradicts the issue-approved contract (site already
  calls `/api/runs`) and the "no parallel run state machine" non-goal.

A is the only option that satisfies the platform-reuse constraint without
either blocking site on a new URL or forking HITL.

## Parts of the how

### Workflow shape (seeded)

Two routes share one DAG; the unused branch auto-passes via `route_mode`.

```
                       deep_research route:
triage -> research -> gate_research -+
                                      |
                       direct_authoring route:
triage -----------------------------> plan_compile
                                      |
                              gate_static -> static_patch (loop inside)
                                      |
                              render_preview -> visual_review -> gate_visual
                                      |
                              visual_patch (loop inside)
                                      |
                              verify_objective  (issue #711 delivered predicate)
                                      |
                              deliver
```

Three human gates: `gate_research`, `gate_static`, `gate_visual`. All three
are `ApprovalGateNode` instances. `direct_authoring` bypasses `research`
and `gate_research` via the FSM's existing route choice inside `triage`.

Nodes (new subpackage `fusion_cowork/nodes/deck/`, registered in the lazy-import
list; office HTTP transport **reuses** the existing
`fusion_cowork/nodes/office/deck_nodes.py` `OfficeDeckNode._op_*` httpx
callers, extracted into a shared helper):
- `DeckTriageNode` — `INIT_TRIAGE`; sets `route_mode` in state and emits
  an edge choice via the engine's conditional-edge mechanism.
- `DeckResearchNode` — `RESEARCHING` + targeted retry via `gap_queries`
  (closes the retry loop inside one node execution).
- `DeckPlanCompileNode` — `PLANNING_AST` + `COMPILING`.
- `DeckStaticPatchNode` — `GATE_STATIC` evaluation + `PATCHING_STATIC`
  bounded loop. Runs even when the human gate approves; the gate decides
  whether the loop is allowed to proceed, not whether evaluation runs.
- `DeckVisualPatchNode` — `RENDERING_PREVIEW` + `VISUAL_REVIEW` eval +
  `PATCHING_VISUAL` bounded loop.
- `verify_objective` — existing engine node (issue #480/#711), consumes
  the deck artifact URI + a deterministic policy ("PPTX exists and
  non-empty, or fallback markdown exists with `delivered=false`"). For
  `FAILED_SAFE` the verify policy fails; for `DELIVERED_DEGRADED` it
  passes (a real PPTX exists, just with degradation flags).
- `DeckDeliverNode` — terminal. Downloads PPTX bytes from office, writes
  workspace file, returns `file_path` for `_collect_artifacts`.

Gate nodes reuse `ops.ops_nodes.ApprovalGateNode` with `require_review`
bound to `${param.gates_human}` (template param). When `gates_human=false`
the gate auto-passes with `auto_passed: true` (existing behavior).

### Seed & defaults

A new template `templates/office_research_deck/template.yaml`:
- `params.gates_human` (bool, default `false`)
- `params.task_title` (string, default `""`)
- `params.task_prompt` (string, default `""`)
- `params.route_mode` (`deep_research` | `direct_authoring`, default `deep_research`)
- `params.trace_id` (string, default `""`)

Seed flow: existing `_seed_template_workflows()` registers the template
under id `office_research_deck` (and `web_aliases: ["office-research-deck"]`).
Because the template's required params all have defaults, the seeded record
carries the raw workflow with `${param.*}` placeholders, and `/api/runs`
assembles per call via the existing `params_obj` branch.

### Trace propagation

`POST /api/runs` handler:
1. Reads `x-trace-id` request header. If present and matching
   `[A-Za-z0-9._-]{1,64}`, use it; otherwise generate `uuid4().hex`.
2. Stores `trace_id` on the run record (new field, persisted via `_persist`).
3. Injects into `message_input` as `initial_input["trace_id"]` so the
   first node picks it up and writes it into `DeckJobState.trace_id`
   (new field).
4. Every adapter (`OfficeHttpAdapter`, `StudioHttpAdapter`) propagates
   `x-trace-id` on outbound HTTP calls. fusion-office / fusion-agent-studio
   accept-and-ignore or echo per their own contracts; cowork does not
   require them to act on it.

Parallel upstream action: file `dahai80/fusion-site#<new>` asking
`coworkFetch` to inject `x-trace-id` (generate per dispatch, pass through
inbound if present). #823 is not blocked on this — cowork-side trace_id
generation is sufficient for end-to-end acceptance; the site issue is a
follow-up that upgrades the correlation to a single shared id.

### State & persistence

`DeckJobState` gains two fields (both Optional, defaulting back-compat):
- `trace_id: str = ""`
- `gates_human: bool = False`

Persistence granularity = **DAG node boundary** (matches platform resume
semantics). Each deck node writes `output_data.deck_state =
state.model_dump()` on success. The platform `_persist(run_id)` already
writes `record["steps"]` (with `output_data`) to the run store; resume
reads `deck_state` back from the last successful step and hands it to the
next pending node as `initial_input["deck_state"]`.

The original #800 `DeckOrchestrator.run()` loop's per-state save is
preserved *inside* each node's execution (in-process crash-safety), but
the durable store write is the node-boundary write. Cross-restart recovery
never re-enters mid-loop — it restarts the interrupted node from the
previous node's `deck_state`. Side effects (office/studio calls) inside
the loop are idempotent on `job_id` + `expected_revision`, so re-running
a node is safe.

`StateStorePort` implementation: `CoworkRunStateStore` is a thin shim
that wraps `RunStateStore` (#726) and stores `state.model_dump()` under
key `deck_state` for the current run. It is constructed per node by the
engine's existing dependency-injection path (#227).

### Production adapters

New module `fusion_cowork/deck_pipeline/adapters/`:

- `office_http.py` — `OfficeMCPPort` over `httpx` against
  `FUSION_OFFICE_API_URL` (default `http://127.0.0.1:11492`):
  - `get_deck_schema` -> `GET /v1/decks/schema`
  - `compile_deck` -> `POST /v1/decks/compile`
  - `render_preview` -> `POST /v1/decks/{id}/preview`
  - `patch_slide` -> `PATCH /v1/decks/{id}/slides`
  - `get_manifest` -> `GET /v1/decks/{id}/manifest`
  - New helper `download_artifact(deck_id) -> bytes` via
    `GET /v1/decks/{id}/artifact` (returns PPTX bytes; used by `deliver`).
  - All requests carry `x-trace-id: <state.trace_id>`.

- `studio_http.py` — `AgentStudioPort` over `httpx` against
  `FUSION_AGENT_STUDIO_URL` (default `http://127.0.0.1:11442`), with
  `x-api-key: $FUSION_AGENT_STUDIO_API_KEY` when set. Calls the studio
  role entrypoints verified in recon:
  - `run_researcher`, `plan_ast_chunked`, `generate_slide_patches`,
    `run_visual_qa`.
  - Exact URL/method mapping is pinned by tests against `httpx.MockTransport`
    fixtures that mirror the studio HTTP contract. If studio does not yet
    expose these as HTTP, an upstream issue is filed against
    `dahai80/fusion-agent-studio` and the adapter is left as the only
    integration point (site end-to-end acceptance will surface this
    immediately).

- `harness_local.py` — `HarnessGatePort` calling fusion-harness Python
  functions directly (`research_gate`, `static_gate`, `visual_gate`).
  fusion-harness is a PyPI package already required at import time
  (issue #190/#196). Adapters translate between cowork port shapes and
  harness shapes:
  - research: harness `score/passed` + component scores ->
    cowork `citation_count` derived from `len(citations)`.
  - static: harness `score/blocking_slide_ids` ->
    cowork `static_score/error_count/warning_count`.
  - visual: harness `defects: list[{slide_id, instructions}]` ->
    cowork `dict[str, list[str]]` grouped by slide_id.

### Artifact delivery

`DeckDeliverNode.execute()`:
1. **High-water-mark rollback** (issue #800 contract): if
   `state.best_revision.revision != state.current_revision`, the deliver
   node first replays the best revision's AST back to office via
   `patch_slide(expected_revision=current_revision, operations=[...])`
   derived from `BestRevision.ast`. This is a cowork-side patch op
   sequence; fusion-office is not modified. After the replay the current
   revision in office equals the HWM content (revision number still
   increments — `L3_ROLLED_BACK_TO_HWM` flag is recorded as today).
2. Calls `OfficeMCPPort.download_artifact(deck_id)` to fetch the PPTX
   bytes (now matching the HWM content).
3. Writes bytes to a workspace-local file
   `<run_workspace>/artifacts/<task_title>.pptx` (sanitized filename).
4. Returns `NodeResult(data={"file_path": <abs path>, "trace_id": ...,
   "deck_state": state.model_dump(), ...})`.
5. Existing `_collect_artifacts` picks up `file_path` and registers it as
   a binary artifact. `GET /api/runs/{id}/artifacts` and the existing
   `/api/runs/{id}/files/...` route serve the bytes. Site already knows
   how to fetch this surface (verified in recon of
   `fusion-site/src/lib/cowork.ts::RunRecord`).

For `FAILED_SAFE` (compile failed), the deliver node writes the fallback
markdown as `*.md` instead — still a real artifact, with the
`verify_objective` predecessor failing the delivered predicate (so
`record.delivered = False`, `terminal_class = "task_failed"` per #720).
Site must check `delivered` (or `terminal_class`), not run status alone.

For `DELIVERED_DEGRADED` (VLM outage / render pool outage), a real PPTX
exists with degradation flags recorded on `state.degradation_flags`;
`verify_objective` passes and `delivered = True`. Site surfaces the
degradation flags as warnings on the artifact card.

### Human gate rejection semantics

`ApprovalGateNode` denial raises a node failure (#216 reject-once). For
#823 v1 the DAG does **not** wire a revision-loop edge from the gates —
rejection fails the run with the human comment surfaced in
`record.error` and `terminal_class = "task_failed"`. Site shows the
rejection reason and offers "re-dispatch with feedback" (a new run).

Bounded revision loops (rejection re-enters the prior phase with the
human comment as a patch instruction) are a follow-up issue; they are
not required by #823 acceptance.

`RunRegistry.start()` and the run summary builder
(`RunRegistry._summary_row`) gain a `trace_id` field. `GET /api/runs/{id}`
returns it. Old runs without the field return `""` (back-compat).

### Human gate rejection semantics

## What's left to the builder

- Exact studio HTTP route paths (researcher/editor/visual_qa) — to be
  confirmed against `fusion-agent-studio`'s OpenAPI surface or routes
  file; if missing, file the upstream issue and proceed with adapter
  stubs raising `NotImplementedError` so the integration point is
  visible (NOT a silent fake).
- Whether `ApprovalGateNode` `require_review` already accepts a
  `${param.*}` substitution — verified in recon that
  `TemplateManager.template_to_workflow()` substitutes before
  `Workflow.from_dict`, so yes, but the seed template must declare the
  field as `${param.gates_human}` literally.
- Whether the run workspace path is available to nodes via
  `current_workspace()` (#776) — yes per CLAUDE.md.
- Test fixture strategy: offline `httpx.MockTransport` for office/studio;
  real fusion-harness Python calls (no model). LLM-touching studio tests
  use the offline stub transport; live acceptance on tx-sh loads the real
  model.

## Testing

`tests/test_issue_823_deck_site_dispatch.py`:
- `test_seed_registers_office_research_deck`: `WorkflowDefStore.get("office_research_deck")`
  returns the seeded record after `_seed_template_workflows`.
- `test_post_api_runs_office_research_deck_returns_202_with_run_id`:
  `httpx.AsyncClient` against the FastAPI app; asserts 202 + non-empty
  `run_id` + `status in {"queued", "running"}`.
- `test_params_gates_human_true_pauses_at_three_gates`: drives the run
  with offline office/studio/harness mocks; asserts three pending
  approvals appear on `/api/permissions/pending` and that approving each
  advances the FSM.
- `test_params_gates_human_false_skips_gates`: same mocks; asserts
  run reaches terminal without pending approvals.
- `test_trace_id_propagates_to_run_record_and_outbound_headers`:
  asserts `x-trace-id` header on outbound office/studio calls (captured
  via `MockTransport` request hooks) and on the run record.
- `test_deliver_node_writes_real_pptx_artifact`: deliver node given a
  mock office that returns PPTX bytes; asserts
  `GET /api/runs/{id}/artifacts` lists a `*.pptx` with size > 0.
- `test_restart_resumes_from_last_deck_state`: kill the registry
  mid-pipeline, rebuild from persisted run store, resume; asserts the
  next pending node receives the prior `deck_state`.
- `test_compile_failure_delivers_fallback_markdown`: forces a compile
  error; asserts `delivered=false` and a `.md` artifact exists.
- `test_invalid_workflow_id_returns_404`: dispatch with unknown id.
- `test_invalid_params_returns_400`: malformed `params.gates_human`.

All tests use offline mocks — no real model calls, no real upstream
services. Live acceptance on tx-sh is a separate checklist step after CI.

## CI / Release / Deploy

1. Branch `feat/deck-site-dispatch-823` in worktree `/tmp/wt-823`.
2. Implement, run focused tests locally, then push and open PR.
3. **All GitHub Actions checks must pass** (lint + format + CLAIM lint,
   test-sqlite matrix ×3 shards, coverage ≥50, test-postgres, test-slow,
   web, security, benchmark-orchestration=100). Local tests do NOT
   substitute.
4. Merge PR after green CI; verify merged main CI.
5. Bump `pyproject.toml` + `fusion_cowork/__init__.py` to next patch
   (v0.5.185), update `CHANGELOG.md`, tag, GitHub Release (English only).
6. Deploy to tx-sh `/opt/fusion-cowork` via the established
   `scripts/deploy-tx-sh.sh` pattern; restart `fusion-cowork-web`.
7. Authenticated smoke inside `ssh tx-sh`: launch a real
   `office_research_deck` run from the local fusion-site build, approve
   three gates, download the PPTX, verify it opens with `python-pptx`.
8. Comment on `dahai80/fusion-cowork#823` with run_id + artifact URL.
9. Comment on `dahai80/fusion-site#252` "cowork side shipped, ready for
   seed-01/seed-02 probes".
10. File `dahai80/fusion-site#<new>` for trace header injection in
    `coworkFetch`.

## Open questions for the builder check

Resolved by builder check 2026-12-16:

- ~~DAG missing third gate + `direct_authoring` research skip~~ — fixed:
  three gates drawn; `direct_authoring` bypass documented.
- ~~Restart granularity~~ — settled at DAG-node boundary; per-node
  `output_data.deck_state` blob + platform `_persist`.
- ~~Revision-aware artifact download~~ — deliver node replays
  `BestRevision.ast` via `patch_slide` when HWM != current, then
  downloads. fusion-office unchanged.
- ~~Gate rejection routing~~ — v1: rejection fails the run, comment
  surfaced in `record.error`. Revision loop = follow-up issue.
- ~~`DELIVERED_DEGRADED`/`FAILED_SAFE` delivered predicate~~ — DAG wires
  the existing `verify_objective` node before `deliver`; degraded passes,
  failed-safe fails. `terminal_class` follows #720.

Still left to the builder:

- Studio HTTP route paths for the four role entrypoints.
- Whether `ApprovalGateNode` accepts a template-substituted boolean
  `require_review` (string "true"/"false" coercion already handled at
  line 890 of `ops_nodes.py`).
- Whether `_seed_template_workflows` correctly refreshes on template
  hash change without clobbering operator edits (verified in recon:
  yes, gated by `_seed_hash`).
