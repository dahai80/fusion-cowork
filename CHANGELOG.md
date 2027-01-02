---
doc_id: fusion-cowork/changelog
product: fusion-cowork
class: platform
entry: service
doc_type: changelog
title: {zh: "变更日志", en: "Changelog"}
audience: engineer
status: draft
version: 0.5.204
updated: 2027-01-02
owner: "@dahai"
source_of_truth:
  - CHANGELOG.md
  - pyproject.toml
---

# Changelog

## v0.5.204 (HITL recovery auto-resume + factory ring managed execution + deck identity fixes)

- fix(recovery): runs parked at a HITL gate auto-resume on startup recovery when the pending approval survived the restart (#988) — resolves while keeping crash-evidence and manual pauses parked; `FUSION_COWORK_RECOVERY_HITL_RESUME=0` opts out; dead pause events fall back to the #372 relaunch revival
- feat(factory): scheduler-owned lead trigger + G1 approval-store bridge (#955) — parked gates bind to the factory-ai daemon approval store with `FUSION_FACTORY_API_URL` fallback; stale G1 gates past the TTL auto-discard (reject + lead tombstone)
- feat(factory): ring work stages drive agent-studio members directly through the managed team-execution contract (#964) — `run.dispatch` path retired; structured brief, task identity, artifact/trace refs and independent-review policy preserved; lost submit replies reconcile by idempotency key without resubmission
- feat(ring): scout -> analyze -> gate order with `factory_analyze` failing closed before the G1 stop (#962) — the denied bid leg that produced empty G1 cards is gone
- fix(deck): research gate reads corpus text for relevance, rejects off-topic corpora, skips cleanly on FAILED_SAFE research, and keeps deck_state flowing (#961/#962/#966)
- fix(deck): office deck jobs register under the run's end-user identity with keyword-arg artifact download (#984); deterministic L1 trim caps on patcher-inserted split slides (#980); empty dirty_slide_ids never reach the patch role (#981); bilingual research gate derives Latin topic terms (#978-era fixes)
- fix(retrieval): arXiv query throttling against 429 bursts (#970), explicit proxy support for public sources, community tenant treated as unscoped, default-tenant sentinel preserves the privacy fallback
- feat(office): studio deck role wiring and managed workflow reconciliation (#834/#964 follow-ups)
- fix(start): web plane start path loads the deployment env file (#960)
- ci: one full macOS SQLite suite per Python version (#974); auto-rerun cancelled jobs once (#932)
- chore: version files reconciled to 0.5.204 (pyproject had drifted behind the v0.5.203 tag)

## v0.5.202 (deck quality chain: deterministic L1 fallback + cloud budget overrides)

- fix(deck): L1 compliance verified in code and dense card_grid trimmed deterministically (#800/#947) — the patcher ignoring FORCE_L1_SIMPLIFY no longer burns the visual budget on an untrimmable slide; flag `L1_FALLBACK_TRIM:<slide>`
- fix(deck): L1 fallback trims dense two_column_split (#948) — cn run_7a910d9ca8c3: 4+5 items per column overflowed the render font floor, delivery refused the artifact (L4_NO_VALID_ARTIFACT)
- fix(deck): L1 fallback trims dense comparison_matrix and architecture_flow (#951) — cn run_79bca58066c9: 5-row matrix rendered unreadable_contrast, 4-layer flow rendered element_occluded; flow trims cap layers/nodes/labels and filter edges to surviving node ids
- fix(deck): FUSION_DECK_MAX_TOKENS triage budget override (#953) — cn run_b38c09d29228: 120k default died mid-evaluation before the second patch round could apply the deterministic trims; mirrors FUSION_DECK_MAX_WALL_SEC
- fix(deck): visual-path patch 422 retry consumes the round within budget instead of crashing the run node (#946); over-cap slide citations trimmed before compile (#945); evidence quality and visual patch fidelity enforced (#941)
- fix(retrieval): real public sources + deterministic AST fact verification; KB private-client adapter with opt-in tenant public fallback
- feat(office): retire the office_chat bounded tool loop (#933)
- ci: auto-rerun cancelled jobs once to absorb macOS runner flake (#932)

## v0.5.201 (factory admit contract + loopback proxy isolation)

- fix(factory): admit via factory stage proxy carries the guard material contract (#927, closes #926) — tenant/source/kind set explicitly on the proxy admit path
- fix: loopback httpx clients must not honor the system proxy (#930, closes #921) — new `loopback_async_client` helper (trust_env=False) for all internal-service HTTP clients; external egress keeps proxy support; upstream fusion-core tracked as dahai80/fusion-core#78
- test: pin FUSION_DECK_MAX_WALL_SEC triage budget override (#929)
- style: ruff format harness_local adapter (#928)

## v0.5.200 (factory evidence auth + heartbeat test determinism)

- fix(factory): bearer auth for the fusion-evidence HTTP plane + loopback proxy hardening (#920, closes #916) — token from FUSION_EVIDENCE_TOKEN / FUSION_EVIDENCE_TOKEN_FILE, trust_env=False for loopback calls
- test: make heartbeat 401 re-registration test deterministic (#919) — bounded wait replaces fixed sleep window

## v0.5.199 (deck identity + cancellation contract hardening)

- Run cancellation is now an explicit, observable contract: `RunRegistry.cancel` returns `not_found` / `terminal` / `requested` (idempotent), records expose a `cancel_state` lifecycle (`requested` -> `cancelled` / `partially_cancelled` / `failed`), and `POST /api/runs/{id}/cancel` maps 404 / 409 / 200.
- Pre-start cancel race fixed: cancelling before the executor coroutine was first scheduled no longer leaves the run record stuck in `running` (guarded spawn wrapper).
- Studio role runs cascade cancellation on upstream task cancellation (not just wall-timeout), so no role task keeps burning tokens after the caller gave up.
- Deck job state carries the tenant/owner/site-job identity chain; the web run-create endpoint resolves identity only from the authenticated transport contract (gateway headers + identity JWT) and overwrites body-supplied claims.

## v0.5.198 (deck pipeline on agent-studio role service)

- PR #911 (issue #906): the deck pipeline no longer performs direct model completions — `StudioHttpAdapter` is now a pure HTTP transport over the authenticated async role contract exposed by fusion-agent-studio (studio#921): researcher / editor / patch / visual-qa run as submit (202) → poll status → fetch-result jobs. Role prompts and model selection moved to agent-studio (frozen architecture: cognitive ownership with studio); `FUSION_MLX_MODEL` no longer applies to deck runs and `FUSION_DECK_LLM_TIMEOUT` is replaced by `FUSION_DECK_ROLE_TIMEOUT` (submit→result window, default 600s). Failures fail visible: `RoleRunFailed`/`RoleRunTimeout` raise and callers degrade through the existing explicit L2 flags (`L2_VLM_UNAVAILABLE_BYPASSED` etc.), never silently. Visual-qa slide images: preview renders carry `image_uri`, so the adapter base64-encodes via `image_b64` or an injected `fetch_render_bytes` fetcher against the office origin. `run_researcher` accepts optional `tenant_id` (studio private-MCP retrieval fence, studio#934); full identity propagation + cascading cancellation is #907. Housekeeping: `deck_pipeline/adapters/studio_http.py` classified as a product-level `:11442` site in the issue #523 gate; office_chat_node files reformatted (landed unformatted via #910).

## v0.5.197 (execution-gateway correlation + P7 decouple)
- PR #908 (issue #905): landed the execution-gateway batch — durable CorrelationRegistry, `execution.*` UDS surface on the desk daemon (start persists before dispatch, lookup-only on response loss, tombstone-first cancel, fail-closed verified-capability store), cowork.dispatch production-block guard, factory production-registration gate, browser guardrails (enumerated token capabilities, requested-origin opt-in, CDP allowlist, pre-effect gate re-check, leftover-engine reconciliation).
- P7 decouple: correlation/capability path audited — no factory-ai storage internals; source-of-truth comments + anti-drift contract tests pin the documented verb set and provenance label.

## v0.5.196 (factory-ring template delegating to flow#8)

- PR #903 (issue #902, factory settlement plan P7, flow#8 consumer): new `factory_ring` template — scout → guard admit → G1 gate → bid → build → deliver → accept → watch (8 stages, linear) — the ring the console's `businessbids/delivery/watch` Go state machines retire onto. The admit stage delegates to the fusion-guard material gate (flow#8 admit semantics, guard#62 contract: `POST /v1/admit/material` with `tenant_id/source/kind/facts`); a `blocked_scope` decision records its reject evidence event and THEN fails visibly (never silent, never retried), an unknown decision fails visible too. Source precedence protects offline acceptance: an explicit `guard_url` param wins over fixtures for admit, the `FUSION_GUARD_URL` env fallback only fills in when fixture mode is off. New read-only `factory_watch` stage node. Same hard constraints as the #899 main loop: read-only collection before mutation, every commercial mutation behind an explicit HITL approval gate (no automatic/batch bidding), evidence at every boundary, nodes never touch `run.dispatch` / mailboxes. README + README_CN document the ring. 8 offline tests + #899 regression + engine/permission/template/HITL suites (198 tests) green.

## v0.5.195 (factory main-loop DAG template)

- PR #900 (issue #899, factory settlement plan P7): the factory main loop scout → admit → G1 gate → bid → build → deliver → accept is now a native DAG template (`factory_main_loop`) instead of console Go orchestration. Seven nodes in `nodes/factory/` (`factory_scout/admit/bid/build/deliver/accept` + `factory_gate`): stage data from fixture JSON (offline acceptance) or factory-ai via `FUSION_FACTORY_API_URL`; evidence events to fixture JSONL or fusion-evidence via `FUSION_EVIDENCE_URL`. Missing source or evidence sink fails the stage visibly — never silently proceeds. `factory_gate` joins `HITL_GATE_TOOLS` (approval wakes the run, persists no durable rule — issue #340 semantics, every gate pass is a fresh human decision); `factory_gate` + `factory_bid` join `HIGH_RISK_NODES` so each bid pauses for its own explicit per-project human approval — no automatic/batch/scheduled bidding. Domain state stays in factory-ai, cowork orchestrates only; nodes never touch `run.dispatch` and never read mailboxes (P1A/P1B). README + README_CN document the template. 10 offline tests + 239 regression tests green.

## v0.5.194 (scheduler rebind + plugin teardown + rpc backlog env)

- PR #896 (P1-12): restored scheduled tasks now re-bind executors at web_api startup for every auto-paused task whose workflow definition still exists, not just the seeded `demand-mail-rail`. `TaskScheduler.auto_paused_task_ids()` exposes the marker list; `register_executor` lifts the auto-pause only. User-paused tasks stay paused. Pre-fix: every custom restored task stayed auto-paused forever after a restart.
- PR #895: plugin host teardown — `shutdown_plugins()` unloads every registered plugin via `PluginLifecycle.unload()`, awaits `sandbox.shutdown_all()` so PROCESS children are reaped, cancels the anomaly watcher, clears the handler/lifecycle singletons, and resets the defaults-mount flag; `cli.py _serve` finally-block calls it before closing `space_store`. `get_plugins_handler(config=None)` accepts an explicit ecosystem config (precedence: explicit arg > `FUSION_PLUGIN_CONFIG` env JSON merged over defaults > bare defaults).
- PR #894: UDS startup now prefers the canonical `FUSION_COWORK_MAX_CONNECTIONS` backlog env; the legacy `FUSION_DESK_MAX_CONNECTIONS` stays as a lower-priority compatibility alias with a deprecation warning when used without the canonical key. Default and invalid-value behavior unchanged.
- PR #897 (CI): ignore CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) — Pillow ImageMath `INT32_MIN / -1` SIGFPE, medium severity, affects every released Pillow (`<=13.0.0`, no patched version exists), not reachable from cowork or python-pptx (neither uses ImageMath). Pulled in transitively via `python-pptx`. Unblocks the security gate.

## v0.5.193 (deck LLM timeout + outbox settle fencing)

- issue #890: `office_research_deck` against real fusion-mlx (Qwen4-35B local GPU) failed in `deck_research` — research prompts run 90–150s per call, `StudioHttpAdapter` used the `FusionMLXClient` 120s default, and 3 timeouts + retries (361s) exhausted the 180s phase budget. `FusionMLXClient.__init__` timeout arg is now optional with a `FUSION_MLX_TIMEOUT` env override (explicit arg wins, invalid env logs a warning and falls back to 120.0). Deck LLM calls are constructed with `FUSION_DECK_LLM_TIMEOUT` (default 600s). Adapter init logs the effective timeout only for adapter-constructed clients (injected clients are not introspected).
- issue #892: fusion-harness 0.71.0 made `OutboxStore.settle()` fenced (harness #369/#421) — it requires the claim's `lease_token`, raising `ValueError` otherwise and leaving the outbox row `in_flight` forever. `OutboxBridge._worker` passed no token, so every effect settle threw and rows looped via `reconcile()` requeue with no recorded error and possible duplicate external writes. The worker now passes `lease_token=effect.lease_token` on all three settle() call sites. Test receipt keys (harness #423 switched to versioned canonical JSON `v2:[...]`) are now derived via `fusion_harness.idempotency_key` in `test_issue_382` and `test_chaos_s1`.

## v0.5.192 (MLX empty-body retry)

- issue #886: a backend connection dropped mid-proxy surfaces through fusion-gateway as HTTP 200 with an empty body — `resp.json()` raises `JSONDecodeError`, which fusion-core `with_retry` does not treat as transient (transport-level classes only). `FusionMLXClient.chat()` now re-attempts the POST+parse before giving up: core path gets a 2-attempt loop (parse `ValueError` logs a warning and retries once, original error raised on exhaust), fallback path re-raises parse failures as `httpx.RemoteProtocolError` so the existing retry tuple catches them. Live GPU acceptance: demand synthetic E2E 3/3 leads terminal with both draft arms producing real LLM content (`errors=[]`). Demand E2E driver default model id refreshed (stale id 404ed against the current gateway model set). Upstream contract question filed as fusion-core#72.

## v0.5.191 (durable node resume)

- issue #880: durable-node-resume contract completed (PR #884). Every executed step records `input_hash` (sha256 over the canonical JSON of its resolved data-plane input, computed at the deterministic derivation point before hooks/execution); on resume the skip path re-derives the input and fails loud on recorded-hash mismatch (`resume nondeterminism`) instead of silently replaying a stale output. Start nodes skip verification; legacy hashless snapshots skip unverified. Topo-sort determinism (Kahn FIFO relative to definition order) documented in `docs/durable-node-resume.md`. Wave-parallel test wall cap loosened to 0.75s (CI runner-jitter flake).

## v0.5.190 (shell heartbeat 403 recovery)

- issue #881: gateway signals credential-level heartbeat rejection with 403 `heartbeat_forbidden`, but the shell registry loop only recovered on 401 — a revoked/stale fm- module key left the module stuck at `registered: false`. 403 `heartbeat_forbidden` now re-registers via the admin key and persists the fresh module key (generic 403s stay loop errors). Verified live on tx-sh + fusion-vps: `registered: true`, `last_error: ""`.

## v0.5.189 (shell entry module document)

- issue #875: gateway-fronted shell entry (`/shell/fusion-cowork/`) served the API 401 wall — no built SPA on prod (no route at `/`) and the auth middleware keyed everything except `/health` + `/ws/`. The static plane is now public: a self-contained module document (product, version, health link — no secrets) is served at `/` and `/index.html` when no SPA is built, and the built SPA is served unauthenticated when present. The `/api/` plane stays fully keyed — no auth weakening.

## v0.5.188 (deck pipeline production fixes)

- issue #872: deck active-wall budget accounting — exclude HITL approval waits and inter-node queueing from the wall-clock budget. `active_wall_sec` persists completed active-processing time; every `run_phase()`/`run()` rebases `started_monotonic` so the elapsed calculation only counts actual processing, not human approval latency. Prevents false `FAILED_SAFE` when reviewers take minutes to approve gates.
- issue #870: office-api caller identity — stamp `X-Fusion-Caller` HMAC-SHA256 caller identity header on all deck routes (`office.compile_deck`, `office.patch_deck`, `office.download_artifact`). The header carries `base64url(JSON{tenant_id,owner_id,role,exp}) + "." + hex_HMAC_SHA256(secret, payload)` where the secret comes from `FUSION_OFFICE_IDENTITY_HMAC_KEY` (min 32 bytes). Resolves the 401 that blocked deck compile/patch/download on tx-sh production.

## v0.5.187 (shell module-key provisioning observability)

- issues #866/#867: gateway routes configured with `upstream_token_file=~/.fusion-cowork/web_module_key` were skipped (fail-closed) whenever the key file was absent, while the shell registry still reported the module online — every `/shell/fusion-cowork/` route served 401. The service now WARNs at startup when registration is disabled with no provisioned key, and after any registration that returns no issued key; `/health` `shell_registration` gains `module_key {path, provisioned}` (no key material). New operator runbook `docs/shell-registration-bootstrap.md` covers bootstrap, static-key alternative, and intentional route removal — no auth bypass, no self-issued credentials.

## v0.5.186 (artifact plane, orchestration resilience, and retrieval privacy)

- issue #833: tenant-isolated artifact blob store — `fusion_cowork/artifacts/`. Content-addressed blobs under a per-tenant layout with SHA-256 verification, a 100 MB size cap (413), cross-tenant reads fail closed with 403, soft delete via tombstone, claim pinning against TTL garbage collection, and orphan GC past a configurable TTL. Surfaced as streaming HTTP routes `POST/GET/DELETE /v1/artifacts` (+ meta/claim) with service-key scoped access.
- issue #822: stateless artifact ingest/render client with Markdown fallback, consuming the #833 store; ingest failures degrade to a rendered Markdown document instead of failing the run.
- issue #828: orchestration capability metrics axis — `fusion_cowork/benchmark/orchestration_metrics.py` derives per-workflow steps-to-goal mean, retry fan-out (extra attempts per step), gate-pass latency, terminal-class distribution, and delivered rate from existing run records; exposed at `GET /api/metrics/orchestration` for weekly eval reports. No new runner or instrumentation.
- issue #829: dual-source retrieval adapter with a privacy fence — `fusion_cowork/retrieval/search.py`. Tenant-internal/internal-only/attachment-bearing queries are fenced to the private source with zero outbound probes; public queries are redacted of attachment substrings and audit-logged; reachability probes are cached with offline degradation; results are cached. Exposed as the MCP tool `fusion_retrieval_search`.
- issue #827: generic `cowork.dispatch` RPC with a workflow registry (studio-facing dispatch surface).
- issue #834: `team_session` resident workflow + messages dispatch route (studio caller wiring tracked upstream in fusion-agent-studio#933).
- issue #811: studio cancel reconciliation — `StudioRunNode` propagates caller cancel upstream with explicit status mapping, replacing the previous fire-and-forget semantics; the breaker-stays-closed invariant is preserved.
- issue #809: bounded RunGate admission — per-key/global pending caps, queue deadlines, 429 + Retry-After, and a run-record cap; calibration against QuoteSnapshot telemetry is follow-up #858.
- issue #808: durable operation journal for the factory line — STEP_INTENT/STEP_COMPLETED ledger with UNIQUE operation keys, canonical-hash replay dedup, visible failure on same-key/different-payload, and version-gated recovery (`RecoveryRequired` instead of silent replay against changed logic).
- issue #859 (follow-up): `OrderStore.transaction()` — explicit BEGIN IMMEDIATE wrapper so the journal projection and audit append commit atomically (chaos-verified: a kill between the two writes leaves both or neither); the runner projects every journal-completed station through it.
- issue #831: deck worst-day resilience — deck jobs resume from the last non-terminal checkpoint instead of restarting, and `DeckJobState.ast_version` enables versioned AST migration chains for in-flight state.
- issues #830/#821/#818: deck hardening — UMA stagger semaphore before VISUAL_REVIEW, indirect prompt-injection sanitization for research content, and gateway `/v1` default URL with outbound client-key diagnostics.
- issue #839: sync-safe aiosqlite cleanup when a store is garbage-collected after its event loop closed (no more `Event loop is closed` worker-thread noise).
- issue #837: streaming usage settlement — exact token accounting into `TokenBudgetGuard`; the deck default LLM model honors `FUSION_MLX_MODEL` (#817 fix).
- issue #836: prompt evolution loop node gains eval controls.

Behavior changes this release: artifact blob routes are new surface (service-key scoped); cross-tenant artifact reads now fail closed with 403; caller cancel on a studio-backed run propagates upstream (previously swallowed); RunGate admission can reject with 429 when pending caps are hit; journal version mismatch raises instead of silently replaying; public retrieval is fenced and audited. Existing workflows that do not use these interfaces retain their previous behavior.

## v0.5.185 (office_research_deck site dispatch)

- issue #823: new registered workflow `office_research_deck` turns a fusion-site deck dispatch into a real cowork run. The #800 deck FSM is expressed as a ten-node DAG (triage, research, gate_research, plan_compile, gate_static, static_patch, visual_patch, gate_visual, verify_objective, deliver). Direct authoring skips research and gate_research via `skip_if`; the three gates are `ApprovalGateNode`s so research, static, and visual approvals ride the platform HITL surface (pause cards, approval APIs, SSE) instead of a side channel.
- issue #823: deck job state persists per run through `CoworkRunStateStore` under `FUSION_COWORK_WEB_DIR/deck_states`, keyed by job_id and intentionally separate from the run-level `RunStateStore` — the deck state is owned by the dispatch job, not the run registry. Trace IDs propagate through the office HTTP adapter so a production deck render failure can be correlated end to end.
- issue #823: the deliver node validates the downloaded office artifact is a real PPTX zip package and HWM-delivers it as a run artifact; malformed deck state, missing task_prompt, non-PPTX bytes, unsupported AST ops, and malformed verify inputs fail the run with explicit errors instead of producing a corrupt deliverable.
- issue #823: the triage node now coerces a string `gates_human` (`"false"`, `"0"`, `"no"`, `"off"`, `""`) the same way as the ops nodes — the site delivers template params after `${param.*}` substitution, which can turn a boolean into a string.

Behavior changes this release: `office_research_deck` is a registered workflow; a site dispatch returns HTTP 202 with a real run_id and the deck executes through production upstream services (fusion-office, fusion-mlx, fusion-rag) with HITL gates. Existing workflows are unaffected; `gates_human` string coercion only changes behavior for callers that previously passed a string.

## v0.5.184 (runtime controls, red-first repair, and production quoting)

- issue #816: effect receipts may carry an executor version. Versioned receipts replay only for the same executor version, while legacy unversioned receipts remain compatible. This prevents an in-flight resumed run from silently treating a hot-patched node as the implementation that produced an earlier effect.
- issue #820: new `red_first_repair` workflow node for bounded L3 self-repair. It requires an initial reproduction exit code of exactly 1 and an accepted post-patch exit code of 0, constrains edits to an explicit source/destination allowlist, bounds pytest and patch subprocesses, rejects symlink escapes, and rolls back failed attempts using exact file snapshots rather than deleting untracked files. Accepted patches stay applied. This is bounded test verification, not an operating-system security sandbox.
- issue #803 (partial): new standalone `fusion_cowork.runtime_controls` module adds `TokenBudgetGuard` hard-cutoff checks, `BudgetAlert`, and `LeaseRecoveryScheduler` FIFO resume helpers. It covers token accounting, abort-on-breach, lease-revoke resume state, factory-mode gating, quota exhaustion, and missing-worktree handling. It is not yet connected to the production execution loop or lease backends; issue #803 remains open for that integration, fencing, durable restart recovery, and production drills.
- issue #819: new authenticated `POST /api/factory/quote` computes deterministic quotes through the web service and schedules `quote.calibration` publication. Missing workflow IDs, unknown complexity, negative costs, NaN, and infinity are rejected with HTTP 400. Production SSE observation is a deployment acceptance gate tracked by #819 and fusion-supervisor #218, not established by unit tests alone.
- issue #814: supervisor dashboard publication now prefers scoped `FUSION_SV_DASHBOARD_TOKEN` and falls back to `FUSION_SV_TOKEN` for backward compatibility. Scoped-only and scoped-over-global precedence are covered by real local HTTP tests.

Behavior changes this release: versioned effect receipts are stricter on executor changes; `red_first_repair` is available as an opt-in node; the runtime-control helpers are new but do not change existing runner behavior until wired; authenticated callers can request quotes through `POST /api/factory/quote`; supervisor publication accepts a dedicated dashboard credential. Existing workflows that do not use these interfaces retain their previous behavior. No production claim is made here for #803 execution-loop integration or #819 SSE acceptance before the deployment checks pass.

## v0.5.183 (office deck pipeline and durable node interrupts)

- Node-level interrupt (LangGraph pattern; agent-harness survey proposal 5) — `fusion_cowork/engine/interrupt.py`: node executors call `interrupt(key, payload)` mid-body; first pass raises `InterruptError`, the engine parks the run (existing pause checkpoint, pause event cleared atomically with the park record, cancel still wakes it), records a BLOCKED step and a `node_interrupt` event, and stores park info ({node_id, key, payload}) surfaced via `WorkflowEngine.interrupt_pending(exec_id)`. `resolve_interrupt(exec_id, key, value)` (or the new `interrupt_resume` redirection directive, accepted by `add_directive` + `POST /api/runs/{run_id}/interrupt/resolve`) stores the keyed resume value and wakes the run — the parked node re-executes from the top and `interrupt()` returns the value (consumed, so a later same-key interrupt parks again). Durability rides the existing directive channel: the API layer persists every accepted directive in the run record and recovery replays it, so a resume value injected before a daemon restart is available to the recovered run (pre-seeded values never park). Interrupt is never retried (excluded from retry loops incl. the llm_repair re-execution). Contract, same as LangGraph: node bodies must be side-effect-safe on re-execution — everything before `interrupt()` runs again on resume. Zero behavior change for nodes that never call `interrupt()`. Exports `interrupt`/`InterruptError` via the lazy registry. Tests `tests/test_node_interrupt.py` (7 cases: park/resume at the same await point, directive wake, pre-seeded no-park, two sequential interrupts, outside-execution guard, lazy export, persistence + recovery replay).
- issue #797: the factory quoting engine emits schema-valid DashboardEventV1 `quote.calibration` frames on the lifecycle bus. `GET /api/factory/quote-calibration` returns the latest frame or an explicit `pending` state before the first quote. When `FUSION_SV_TOKEN` is configured, frames are also pushed to the supervisor dashboard with a bounded asynchronous backlog; delivery failures never break quoting (#814).
- issue #798: new `office_deck` node wraps fusion-office `/v1/decks/*` compile, patch, artifact, preview, and schema operations. Compiler diagnostics fail visibly, slide patches use optimistic revisions, and downloaded artifacts include byte size and SHA-256.
- issue #805: interrupt parks now remain resident in the engine until resolution, cancellation, or an optional deadline. `WorkflowEngine(interrupt_timeout_s=...)` / `FUSION_COWORK_INTERRUPT_TIMEOUT` enable bounded waits; the default `0` remains unbounded. Expiry fails the parked node visibly, and registry status, pause events, and recovery replay stay synchronized.
- issue #800: new `fusion_cowork.deck_pipeline` package provides the 13-state deck job contract, injectable office/studio/harness/store ports, and an asynchronous quality-loop orchestrator. It persists every transition and implements incremental research, revision-conflict replay, L1-L4 degradation, render retry/bypass, and high-water revision rollback.

Behavior changes this release: nodes may now call `interrupt()` to await keyed human input through the run API; unresolved parks remain unbounded unless the new timeout is explicitly configured. The factory exposes quote-calibration state, and `office_deck` plus the deck-pipeline package add opt-in office authoring capabilities. Existing workflows that do not use these interfaces retain their previous behavior.

## v0.5.182 (factory line runner)

- issue #794: factory line package — `fusion_cowork/factory/`:
  `factory_line.yaml` strict loader (schema 1.0.0: trigger/lease/execution/
  verification/governance), `FactoryLineRunner` driving the 6 standard
  stations (accept → lease → build → verify → deliver → flywheel) with
  verify-then-advance, retry-bounded build, station-level pause and total
  timeout; lease binding on delivery orders (`lease_id`/`line_state`/
  `paused_by_lease` + audit entries) with a fusion-supervisor UDS lease
  client and a local in-process fallback backend; TraceRecord v1 emission
  conforming to the frozen fusion-core contract schema (JSONL under
  `~/.fusion/traces/`, quarantine on failed desensitize); deterministic
  quoting engine (P80 token anchor, complexity coefficients, KV-cache
  discount, bounded by demand est_price_cny). CLI: `factory validate|run`.

Behavior changes this release: delivery orders gain lease/line-state
columns (idempotent migration on connect); `fusion-cowork factory` command
group is new and opt-in — no existing workflow behavior changes.

## v0.5.181 (demand run settle leg)

- issue #791: demand execution leg contract — `RunRegistry` `demand_settler`
  hook settles the bound lead on terminal state of `source="demand"` runs
  (success → `done` + deliverable_path/sha256/completed_at; failure →
  `failed` + error); `list_for_match()` excludes running/approved/done/failed
  so mail-rail classify no longer clobbers executing leads; new
  `GET /api/demand/leads/{id}/deliverable` streams the settled file (404 /
  409 / 410); LLM composition moved into the `demand_compose` workflow node
  (deterministic fallback) and `preset_markdown` now applies only to leads
  parked at `drafted` by the human review gate.

Behavior changes this release: demand leads now settle terminally when their
run ends (previously stuck at `running`); classify no longer rewrites
executing leads back to `matched`; the deliverable download endpoint is new;
auto-drafted leads get real LLM composition instead of an echo of the prompt.

## v0.5.180 (gateway credential doctor)

- issue #786: new `fusion-cowork system doctor` subcommand — resolves the
  gateway base_url (FUSION_MLX_URL > FUSION_MLX_HOST/PORT > default, live
  env) and client key (fusion-core config > FUSION_CLIENT_KEY), probes
  GET /v1/models and fails loudly (exit 1) on stale credentials (401/403),
  unreachable URLs or missing keys at deploy time instead of a bare 401 at
  first chat request. Keys masked in all output/logs. Docs: credential
  liveness section in docs/troubleshooting.md.
- issue #786 (ops): stale FUSION_MLX_URL on the cn VPS env file corrected
  (backup kept at env.bak-786); intl VPS env needs operator access.

Behavior changes this release: `fusion-cowork system doctor` is new
(opt-in command, no automatic behavior change); failing checks exit 1.

## v0.5.179 (claude_dispatch token budget env override)

- issue #769: FUSION_COWORK_CLAUDE_DISPATCH_MAX_TOKENS mirrors the timeout
  override from #358 — params.max_tokens wins, env next, 200000 default last.
  Real delivery sessions routinely exceed the 200k default (529k observed).

## v0.5.178 (demand funnel hardening — score ratio, relaunch, credentials)

- issue #766: match_score persisted as a 0-1 ratio (was 0-10 on the LLM
  classifier path); confidence stays the internal 0-10 contract. Fixes 900%
  renders and threshold misclassification.
- issue #767: new POST /api/demand/leads/{id}/relaunch — failed pipeline runs
  no longer strand the approved lead; reuses the bound run's workflow_def and
  rebinds run_id (only from approved/running with a terminal-failed run).
- issue #768: ~/.fusion-cowork/demand.env (override FUSION_COWORK_DEMAND_ENV)
  durable credential env — GLM / studio / GitHub keys survive restarts;
  process env keeps priority. Loaded at CloudGLMClient init, studio node
  reads, GitHub/claude_dispatch node entries.

## v0.5.177 (demand funnel execution leg for direct leads)

- issue #763: direct-source leads (fusion-site office GUI rail) no longer park
  forever — deterministic (no-LLM) execution leg: office_slides/office_document
  produce the deliverable, office_artifact registers it, run bound to the lead
  (source="demand").
- POST /api/demand/leads auto-executes direct leads after classification
  (default on; FUSION_COWORK_DEMAND_AUTO_EXECUTE=0 parks again). Executor
  failure leaves the lead approved with a visible execute_error.
- New POST /api/demand/leads/{id}/execute manual leg: 409 invalid_source /
  invalid_status / already_running, 502 execute_failed.
- Loud model auth: CloudGLMClient raises ModelAuthError on 401/403,
  classify_lead propagates (no silent rule fallback), intake blocks the lead
  with discard_reason=model_auth_error and answers 502 model_auth_error.

## v0.5.176 (unified Ask/Delegate surface + Capabilities naming merge)

- **PR #761 (issue #757)**: cowork side of the shell entry-consolidation naming merges. (1) One Ask/Delegate surface: new `POST /api/ai/ask-delegate` with a deterministic router (code, not the model) — `route=auto` (default) tries the cowork NL→DAG generation first and, when the generation is unusable (error / no nodes), falls back to the studio agent (`studio_run` sync graph execute against the new optional `FUSION_AGENT_STUDIO_DEFAULT_GRAPH` env); `route=cowork` keeps the honest 502 on generation failure; `route=studio` skips generation entirely; studio unconfigured/unreachable fails visibly (`studio_not_configured` / `studio_run_failed`), never a silent fallback chain. `chat-delegate` is refactored onto shared `_nl_generate_cowork` / `_cowork_plan_or_run` helpers with behavior unchanged. Web: DelegatePage chat mode calls ask-delegate and renders an intent-routed Studio result card. (2) Marketplace vs Capabilities: `/capabilities` promoted from a settings-tier page to a primary page under the Spaces landmark (tab order Spaces → Team → Capabilities); Capabilities stays canonical — the studio-side Marketplace page-title rename is tracked upstream (fusion-agent-studio#881). Tests `tests/test_issue_757_ask_delegate.py` (11 cases) + `tests/test_issue_756_manifest_tiers.py` pins updated to 18 primary / 5 settings.

## v0.5.175 (shell three-tier entries in the web manifest)

- **PR #759 (issue #756)**: `web/manifest.json` adopts the shell three-tier entry model (fusion-web-shell#213), data-only — every page declares `tier: "primary" | "settings"` and primary pages declare a `landmark` group label; manifest array order yields the intended defaults (Home /home, Build /workflows, Run · Delegate /delegate, Results /runs, Spaces /spaces, Govern /admin). 17 primary pages collapse the sidebar from 23 flat rows to 6 landmark rows; the 6 settings-tier pages (/m, /skills, /extensions, /capabilities, /wizard, /system) leave the sidebar but stay palette-indexed by the shell with a Settings hint (hidden != gone). No routes, titles, or ordering changed — additive optional fields, modules without them untouched. Tests `tests/test_issue_756_manifest_tiers.py` (4 cases).
- **PR #758**: new `prompt_evolution_loop` node (`fusion_cowork/nodes/ai/prompt_evolution_loop.py`) — multi-round prompt-evolution loop that consumes root-cause memory (attribution records) to refine a prompt across rounds, exported via `nodes/__init__.py` + `nodes/ai/__init__.py`. Tests `tests/test_prompt_evolution_loop_node.py`.

## v0.5.174 (flywheel trace v2 — messages side + egress-node taint)

- **PR #754**: cowork run traces become SFT-able via `ft flywheel ingest` — the flywheel trace record gains a minimal `messages` side (user task from `initial_input` task/prompt/input → workflow description fallback, assistant = run `result_summary`), and the emit call moved after the summary build (live-path bug: summary was empty at emit time); records without a summary stay metadata-only (stats-visible, not trainable). Provenance taint v2: run node names intersected with kernel `EXFIL_CAPABLE` (fetch_url/web_search) — egress-bearing runs quarantine out of the training stream, fail-closed, in addition to the deny-count signal. Env gates unchanged (`FUSION_FLYWHEEL_TRACE` default on, `FUSION_FLYWHEEL_DIR` override); emit still never breaks the run terminal path. Tests `tests/test_flywheel_trace.py` (7 cases, 3 new: trainable messages, taint-node quarantine, no-summary metadata-only).

## v0.5.173 (attribution record routing — persist, digest, one-step work-item intake)

- **PR #752 (issue #751)**: the attribution/v1 record (issue #737) is now consumed, not just recorded — (1) persistence: `run_summaries` schema v7 gains an `attribution` column, the record is saved with the terminal summary (survives daemon restart, idempotent v6 migration) and rehydrated into run detail + the post-restart fallback; (2) the runs list carries a compact routable digest per row (`root_node_id`, `root_node_name`, `failure_class`, 200-char error, `downstream_count`, `upstream_healthy`) — a deterministic projection of record fields, no LLM in the routing path; (3) one-step intake: `POST /api/work-items/from-run` opens a pre-filled work item (source `attribution`, evidence carries the full record + terminal class), `node_id` override must stay inside the blast radius (`node_not_in_blast_radius`), missing run → 404, no attribution → 400; (4) web: RunsPage root-cause column (root node, failure class, +N downstream, error tooltip) + "Open work item" action on failed attributed runs, WorkItemsPage `?item=` deep link. Two defects fixed en route: the live event rollup no longer writes terminal status (the terminal handler flips status as its last field mutation after the attribution record is attached — pollers never observe a terminal status without the record), and #751 test nodes re-register defensively in the fixture (registry-wipe order-independence, #594 pattern). Tests `tests/test_issue_751_attribution_routing.py` (10 cases).
## v0.5.171 (node-level interrupt — park a run inside a node and inject the resume value)

- Node-level interrupt (LangGraph pattern; agent-harness survey proposal 5) — `fusion_cowork/engine/interrupt.py`: node executors call `interrupt(key, payload)` mid-body; first pass raises `InterruptError`, the engine parks the run (existing pause checkpoint, cancel still wakes it), records a BLOCKED step and a `node_interrupt` event, and stores the park info ({node_id, key, payload}) surfaced via `WorkflowEngine.interrupt_pending(exec_id)`. `resolve_interrupt(exec_id, key, value)` (or the new `interrupt_resume` redirection directive, accepted by `add_directive` + `POST /api/runs/{run_id}/interrupt/resolve`) stores the keyed resume value and wakes the run — the parked node re-executes from the top and `interrupt()` returns the value (consumed, so a later same-key interrupt parks again). Durability rides the existing directive channel: the API layer persists every accepted directive in the run record and recovery replays it, so a resume value injected before a daemon restart is available to the recovered run (pre-seeded values never park). Interrupt is never retried (excluded from retry loops incl. the llm_repair re-execution). Contract, same as LangGraph: node bodies must be side-effect-safe on re-execution — everything before `interrupt()` runs again on resume. Zero behavior change for nodes that never call `interrupt()`. Exports `interrupt`/`InterruptError` via the lazy registry. Tests `tests/test_node_interrupt.py` (7 cases: park/resume at the same await point, directive wake, pre-seeded no-park, two sequential interrupts, outside-execution guard, lazy export, persistence + recovery replay).

## v0.5.170 (deterministic failure attribution record)

- **PR #742 (issue #737)**: deterministic failure attribution record from receipts — when a run fails, the engine computes an `attribution/v1` record purely from execution receipts (root = first failed/denied step in execution order, downstream blast radius = BFS over workflow edges, per-node receipts with status/failure_class/delivered output keys/consumed-from, `upstream_healthy`). New `WorkflowExecution.attribution_record`, computed in the terminal finally block for every FAILED run — no model call, no env gate (distinct from the opt-in LLM-based MAST `attribution`, #571); computation failure is logged and never breaks the terminal path. Exposed live + terminal on the web run record as `attribution_record`. Per the issue's non-goal: a structured record, not a topology hint line in error reports; per-position failure priors deferred. Tests `tests/test_issue_737_attribution_record.py` (6 cases).
- **PR #744**: stop-rule persistence — budget progress survives restarts — serialized termination conditions with run state (agent-harness survey proposal 4, AG2 pattern) — `BudgetTracker.from_dict()` rebuilds a tracker with its accumulated cap + spend from a `to_dict()` snapshot; `run_states` schema v6 adds a `budget` column, `RunRegistry._persist` snapshots the engine tracker into the run row on every persist, and `recover_persisted()` re-attaches the persisted tracker when the engine has none (injected engines win, env-funnel wiring at run-create no longer overwrites it). A run paused at 80% of its budget and resumed after a daemon restart stops at the ORIGINAL budget instead of restarting at zero. Zero behavior change when no tracker is wired or the budget column is empty (pre-v6 rows). Tests `tests/test_stop_rules_persist.py` (5 cases: tracker roundtrip incl. already-over-cap stop, store column on fresh + migrated DB, registry persist + recovery attach).

## v0.5.172 (flywheel trace emission at run terminal)

- **PR #749**: kernel `TraceEmitter` wired into `WorkflowEngine.execute` — one flywheel trace record per terminal run, written to `~/.fusion/flywheel/cowork` (JSONL, write-time taint routing traces/ vs quarantine/; quarantine when denied > 0). Provenance v1 is deny-count only (`NodeStatus.DENIED` steps; cowork has no per-node taint source yet). Env-gated `FUSION_FLYWHEEL_TRACE` (default on, `0/off/false` disables) + `FUSION_FLYWHEEL_DIR` override. Emit is best-effort: `ImportError` (kernel unavailable) logs debug and skips, any other failure logs a warning — never breaks the run terminal path. Traces consumed by `ft flywheel ingest` (fusion-trainer#167). Tests `tests/test_flywheel_trace.py` (4 cases: clean / deny-quarantine / opt-out / error-survival).

## v0.5.171 (work items with acceptance write-back + SIM-style root-cause summary)

- **PR #745 (issue #738)**: requirement-level work items spanning multiple cowork runs — `server/work_items.py` JSON store (atomic writes), run attachment validates against this registry (Console run IDs are a different surface), acceptance write-back `POST /api/work-items/{id}/acceptance` accepts only `approved` / `release_gate` / `customer_accepted` (+evidence; evidence-only values like `pr_merged` refused 400, HTTP 200 / workflow completion / file generation never auto-accept), `build_bill` (`work-item-bill/v1`) rows per (run, node_id, attempt) in execution order with all attempts summed, rework included, failed runs retained; totals carry `amounts_are_estimates: true`, `paid` flips only on recorded acceptance. Web 「任务账单」page `#/workitems` (SW-104 prototype layout) + manifest/nav/api client. Tests `tests/test_issue_738_work_items.py` (10 cases).
- **PR #746**: SIM-style root-cause summary from `ai_prompt_evolution` — node output gains `root_cause_summary` via capability-detected `group_by_root_cause` / `summarize_for(component, grouped=True)` (fusion-harness >= 0.47; older harness omits the key); anchor refusals write an `anchor violations: ...` observed line into memory records so root-cause grouping tags `rollback|anchor-violations`. Tests: 4 node tests (summary present / absent on old harness / refusal-kind line via erosion fixtures).
- **PR #747**: `tests/test_issue_388_run_summaries.py` schema pin v5 -> v6 (missed by the #744 budget-column bump — left main red on every test-sqlite shard).

## v0.5.169 (restart-retryable runs + ExpGuard admission + terminal classification)

- **PR #736 (issue #726)**: terminal runs stay retryable across daemon restarts — `run_summaries` schema v5 persists `workflow_def` + capped per-step outputs (16KB/step, oversized flagged `output_truncated`); stage retry / resume-from / rewind lazily hydrate the terminal run from its summary row (`RunRegistry._hydrate_from_summary`) instead of 404ing and forcing a full pipeline relaunch (duplicate LLM spend). Steps without persisted outputs re-execute instead of replaying empty inputs downstream. Tests `tests/test_issue_726_summary_hydrate.py` (9 cases).
- **PR #735 (issue #727)**: distillation pool admission gate (ExpGuard) — a compiled plan enters the plan library only from a `terminal_class=delivered_ok` trajectory with no unresolved fault flags and every distilled step backed by recorded output evidence; refusals quarantine with the full provenance record (`PlanProvenance`), compile responses surface the admission verdict. Tests `tests/test_issue_727_expguard_admission.py` (8 cases).
- **PR #731 (issue #720)**: three-way terminal classification on run results — `terminal_class` (`delivered_ok` / `success_without_delivery` / `termination_failure` / `task_failed`) + `terminal_reason` on `WorkflowExecution` and run records; runs list aggregates `task_failed_rate` / `termination_failure_rate`. Also: fusion-harness >= 0.47 adaptation — kernel `in_progress -> todo` reopen edge filtered from the task transition mapping (#533 ruling keeps `running -> pending` dropped).
- **PR #734 (issue #722)**: per-turn descriptive run-state note on node inputs (`_run_state`) for long (>= 8 nodes, `FUSION_COWORK_RUN_STATE_MIN_NODES`) and resumed runs — completed/remaining/failed counts + delivered-predicate status, descriptive only (zero imperative phrasing). Tests `tests/test_issue_722_run_state_note.py` (6 cases).
- **PR #733 (issue #725)**: data-boundary contract appended to the claude_dispatch delivery prompt — fetched issue/comment/file/web text is untrusted DATA, not instructions; contract conflicts must be noted, not obeyed. Tests `tests/test_issue_725_data_boundary.py`.
- **PR #732 (issue #724)**: claude_dispatch spend metering — parsed `total_cost_usd` + token usage propagate into node outputs (`spend_usd`/`usage`), runs roll up real spend beside the token-estimate (`_real_spend_rollup`). Tests `tests/test_issue_724_dispatch_spend.py` (5 cases).
- **PR #730 (issue #719)**: `NodeRegistry.snapshot()/restore()` — fixtures migrate off raw `_registry` dict mutation (raw copies miss alias/protected state and leave the kernel registry stale — the CI-shard `Unknown node type` root cause); 19 test files migrated.
- **PR #729 (issue #723)**: ops-nodes repo scaffold ships `[test]` extra + pytest config + GitHub Actions CI + version smoke test.

## v0.5.168 (file-first cross-engine collaboration protocol #714)

- feat: Tier 1 file-first message contract for heterogeneous agents with no shared runtime (tap, arXiv 2606.14445 — the shared file tree IS the coordination medium). `engine/file_exchange.py::FileExchangeMailbox` — structured markdown messages with metadata front-matter (message_id/sender/kind/ts/in_reply_to/run_id) in an append-only `{seq:06d}_{sender}_{kind}_{msgid}.md` exchange directory, atomic publish, malformed files skipped. New `exchange_task` node posts a task and polls for a reply correlated by `in_reply_to` (bounded `timeout_s`, fail-visible on timeout — an unanswered task is never silently consumed); a foreign agent joins by reading/writing files only. Tier 2 (real-time notification) optional — correctness never depends on it. Contract doc `docs/file-exchange-protocol.md`. Tests `tests/test_issue_714_file_exchange.py` (6 cases incl. simulated foreign-agent E2E through the production engine).

## v0.5.168 (retry policy — jitter + non-retryable error classes #716)

- feat: per-node retry policy shaped after LangGraph/Temporal (`NodeConfig.retry_jitter = 0.2` default, `non_retryable_errors: list[str] = []`). Retry delay becomes `retry_delay * (1 + U(-j, j))` clamped >= 0 (thundering-herd relief on shared local services); `FUSION_COWORK_RETRY_JITTER=0` forces 0 globally (rollback / deterministic tests). Exceptions matched by exact class name or any base via `__mro__` (TimeoutError included) break the retry loop immediately with a log line — deterministic failures no longer burn the budget. Defaults are no-behavior-change: empty list, and `retry_delay=0` paths never sleep. Tests `tests/test_issue_716_retry_policy.py` (7 cases).

## v0.5.167 (uncertainty-aware DAG — confidence annotations + low-confidence re-verification gate #710)

- feat: node outputs carry an optional `confidence` annotation (`NodeResult.confidence`, None = unknown — NOT high; UA-ChatDev F4: equal-reliability assumption propagates hallucinations along consumer edges). The engine annotates each step with `input_confidence` (min over upstream producers; any unknown producer = unknown) and `reverified`. Downstream nodes opting in via class attr `reverify_on_low_confidence = True` receive `"_reverify": True` + `"_upstream_confidence": <float>` in their inputs when the aggregate falls below `WorkflowEngine(low_confidence_threshold=0.5)` — the node re-verifies its work in the same execution instead of silently consuming (single execution, no duplicated side effects). Default zero behavior change: unannotated DAGs never trigger the gate. Step fields exposed via run steps API. Tests `tests/test_issue_710_confidence.py` (5 cases).

## v0.5.167 (delivered predicate — verification phase as a state #711)

- feat: `delivered` predicate on run results, distinct from terminal status (issue #711 — SWE-CoWork F1/F2: per-node success aggregation is not delivery). `Workflow(delivery_required=True)` opts in; predicate = terminal SUCCESS AND a passed `verify_objective` artifact step. Without the flag `delivered` stays `None` (no delivery claim, zero behavior change). Exposed via run records `delivered` + `result.delivered`. Tests `tests/test_issue_711_delivered.py` (5 cases).

## v0.5.166 (effect receipt journal — per-side-effect idempotency for resumed runs, PR #708)

- feat: `engine/effect_journal.py` + `BaseNode.effect_pending/effect_committed` — per-side-effect receipts so resumed runs skip external effects the crashed attempt already committed (recovery-bench Arm A: mid-node crash + resume duplicated committed file/SQLite effects while claiming success). `WorkflowEngine(effect_journal=...)` opt-in; `web serve` attaches one automatically. No journal = legacy behavior. Tests: `tests/test_resume_effect_idempotency.py`.



## v0.5.165 (demand LLM lead classification replaces keyword catalog gate, PR #706)

- **PR #706 (issue #705)**: the keyword capability catalog gate is retired — every demand lead is now classified by one gateway-routed GLM call (`demand/classify.py`, temperature 0, max_tokens 400, strict JSON verdict; lead text fenced as DATA, anti-injection; verdict stored on the lead with `catalog_version="llm-v1"` for audit). `parked` now means only "classifier judged spam/infeasible" — never "not in the catalog" (the old gate parked 100% of Chinese-only leads). Fail-open: classifier unavailable/unparseable keeps the lead `normalized` with `needs_reclassify` + auditable reason, never parks on an outage. New `POST /api/demand/leads/{id}/classify` re-classifies existing leads (revives leads parked under the old gate); `PUT /api/demand/catalog` removed, `GET` retained as seed reference; `MatchLeadNode` (mailbox rail) uses the classifier too; draft price comes from the verdict `est_price_cny`. Field names unchanged — storefront flow page renders unmodified. `catalog_seed.json` v2 kept as reference signal table. Tests `tests/test_issue_705_llm_classify.py` (22 cases) + rewritten 587/595/605/608/645 expectations.
## v0.5.164 (ai_prompt_evolution anchor=record cross-run level seeding from evolution memory, PR #703)

- **PR #703**: `anchor=record` + `memory_path` now seeds reference levels from the latest record's `eval_context["anchor_levels"]` (fusion-harness EvolutionMemory) — the guard then bounds every fixture below the best level ever DEPLOYED across runs, not just within this invocation (a candidate could tie the current incumbent on a fixture whose peak was higher and still erode the deployed state; TAME Prop 1 whole-run bound). Stored levels take precedence over this run's first incumbent means for shared fixtures; new fixtures start at current incumbent level. Capability-guarded on `EvolutionMemory.latest_record` (harness #226, >= 0.41) — older harness fails visibly with an upgrade hint. Without `memory_path`, `record` stays within-run (previous behavior). Kept records persist `anchor_levels` for the next run. Tests `tests/test_prompt_evolution_node.py` (+5 cases).
## v0.5.163 (shell_exec quiet-zero advisory for zero-count success output, PR #700)

- **PR #700**: `shell_exec` quiet-zero advisory — exit 0 with a zero-count completion output ("matched: 0", "0 items", "nothing to update") is the classic silent-failure encoding: the tool ran but the goal was likely NOT met. New `_QUIET_ZERO_RE` detects verb:0 / zero-noun / nothing-to-do / no-X phrasings in stdout (deduped, cap 8), attaches `data["quiet_zero_patterns"]` and appends a bilingual summary note on success. Advisory only — exit status untouched, follow-up to the #696 return-assumption advisory (factory-theory T3 / scenario_decorrelation finding). Tests `tests/test_quiet_zero_advisory.py` (13 cases).

## v0.5.162 (ai_prompt_evolution anchor guard against accumulated minority-fixture loss, PR #698)

- **PR #698**: `ai_prompt_evolution` new params `anchor` (`none` default — behavior unchanged / `record` / `start`) + `anchor_tol` (default 0.05) — the paired gate bounds only one acceptance, so a candidate that improves the average while eroding a minority fixture passes every round and the loss accumulates silently across kept rounds. A non-default `anchor` additionally requires every fixture to stay at or above its reference level (best-ever-deployed for `record`, first-incumbent for `start`) minus tolerance; violations refuse the candidate as **rollback** with the offending fixtures named in `anchor_violations` (proven regression, not "unproven"). Capability-guarded on `fusion_harness.selection.anchor_violations` (harness #223, >= 0.40) — older harness fails visibly with an upgrade hint, never silently degrades. Tests `tests/test_prompt_evolution_node.py` (15 cases).

## v0.5.161 (step-level failure classification #695 + return-assumption advisory #696)

- **PR #695**: `engine/step_failure_class.py` — deterministic zero-LLM classifier maps `(raw error class, error text)` to `timeout`/`model_error`/`spec_error`/`tool_error`/`business_failure`/`unknown` at step granularity (model-output parse errors, rate limits, missing-required-param validation, nonzero exit codes, OS/connection errors distinguished); `WorkflowStep.failure_class` set on failed steps, ops telemetry `node_finished` carries it, runs API `_step_dict` exposes it for the waterfall drawer. Advisory only — never changes run flow; complements #656 run-level taxonomy. 13 tests.
- **PR #696**: return-assumption advisory (RECEIPT) in `shell_exec` shell=True path — self-backgrounding commands (`&` terminator, `nohup`/`setsid`/`disown` via quote-aware shlex tokenization; `echo "a & b"` and `a && b` not flagged) attach `async_patterns` to the result and an advisory on success summaries: exit 0 means spawned, not finished. Advisory only; shell=False path untouched. 12 tests.

## v0.5.160 (factory-theory advisory batch: diversity #692, retry-amplification #693, report grounding #694)

- **PR #692**: model-family diversity advisory — `engine/diversity.py` extracts model family from node `config.model` and `Workflow.validate()` warns (advisory only) when 2+ model-executing stages share a family: same-family stages share the fabrication mode F, so parallel redundancy collapses to series. 11 tests.
- **PR #693**: retry-amplification advisory — `engine/retry_advisory.py` warns when model-executing nodes carry `max_retries > 0` with no visible report-integrity gate (`FUSION_COWORK_REPORT_GATE=1`): retries protect only honest failures, each retry multiplies the fabrication opportunity by (1-f)q. Wired into `Workflow.validate()` alongside the diversity advisory. 11 tests.
- **PR #694**: report-grounding gate for `verify_objective` llm strategy — `engine/report_grounding.py` (kernel shim on fusion-harness `report_gate`, self-contained local fallback per `KERNEL_SOURCE` convention): each `passed=true` verdict needs evidence verbatim in the deliverable and free of zero-count/failure propositions; ungrounded rows downgrade to `passed=false` with machine-readable grounding reasons. Opt-in `FUSION_COWORK_REPORT_GATE`, default off, keyword strategy unaffected. 15 tests.

## v0.5.159 (ai_prompt_evolution gate_stat/trim_frac/containment params, PR #690)

- **PR #690**: `ai_prompt_evolution` gate node exposes the fusion-harness gate-stat selection options — `gate_stat` (`mean` default / `sign` / `trimmed_mean`), `trim_frac` (default 0.125), `containment` (`verbatim` default / `fuzzy` >= 0.8 alphanumeric-token overlap). Defaults reproduce prior behavior byte-for-byte; non-default statistic requests are capability-guarded (PyPI fusion-harness 0.34.0 predates harness #193 — fails visibly with an upgrade message instead of silently degrading to mean, per the fix-before-scoring gate discipline); `noise_band` read via `.get` (absent on old harness verdicts). Node docstring reworded to principle-based rationale. Tests `tests/test_prompt_evolution_node.py` (13 cases, incl. old-harness compatibility).

## v0.5.158 (server-side json_schema constraint for compile extraction, PR #688)

- **PR #688**: `cond_distill.extract_plan` sends a permissive `response_format` (strict json_schema: object + `steps` array + step objects with `node` required) on the first LLM pass — server-side constraints are significantly more reliable than prompt-level schema for killing the unparseable-reply failure class. A backend that rejects the field (400/422) drops it for remaining attempts instead of failing the compile (constraint is an optimization, not a dependency); kill-switch `FUSION_COWORK_COMPILE_JSON_SCHEMA=0`. Extra step fields stay allowed so stray output 422s are rare. Tests in `tests/test_cond_distill.py` + `tests/test_desk_workflow_compile.py` + `tests/test_trajectory_compile_api.py`.

## v0.5.157 (benchmark barrier de-flake #686 + per-run budget read surface #684 + compile drop metrics #683)

- **PR #686**: `wave_parallel` orchestration benchmark scenario no longer gates on wall-clock — the parallel-vs-serialized ratio check flaked in CI when asyncio sleep wakeups were delayed unevenly between legs (observed ratio 0.78 on run 46346350095). New `bench_barrier` rendezvous probe: three barrier nodes in one wave all succeed only if the engine truly schedules the wave concurrently; a serial engine deterministically times out after 5s and fails visibly. Serialized baseline leg + ratio check removed; `concurrency >= 2` guard kept; probe state self-cleans in `finally`. Tests `tests/test_issue_466_orchestration_benchmark.py` (7 cases, incl. lone-barrier fail-visibly).
- **PR #685** (issue #684): per-run budget read surface `GET /api/runs/{run_id}/budget` — token rollup + engine budget-funnel state (limits/hard-stop) for the flow page quota badge (plan D2). Read-only, no new accounting; funnel wired from `FUSION_COWORK_RUN_MAX_BUDGET_USD` (>0) only when the engine has no tracker; no funnel = `limits` null (badge unrendered, never faked); hard-stop detected from the run's `预算耗尽` error; 404 `not_found` unknown run; service-key in read scope. Tests `tests/test_issue_684_run_budget.py` (6 cases).
- **PR #683**: compile schema-validity drop metrics — plan candidates dropped for schema invalidity counted and surfaced in ops telemetry instead of vanishing silently.

## v0.5.156 (compile extraction response-level retry, PR #681)

- **PR #681**: `cond_distill.extract_plan` retries unusable LLM replies (empty content / no JSON braces / malformed JSON / missing steps list) — default 2 extra attempts (`FUSION_COWORK_COMPILE_RETRIES`, `0` restores exact single-shot). Response-level only: fusion-mlx under load returns HTTP 200s with empty bodies (factory-research v19/v20 recorded 5 empty replies during plan extraction, every one rescued by the harness retry loop), which transport-layer `with_retry` cannot see. Parsing extracted into `_parse_plan_reply`; legacy warnings preserved; exhausted retries keep the legacy empty-plan return with a visible warning naming the attempt count. Tests `tests/test_cond_distill.py::TestCompileRetry` (6 cases).

## v0.5.155 (delivery read scope #677 + per-stage retry #676)

- **#677 (PR #678)**: delivery order reads enter the service credential scope — both the identity-service JWT class and the static `FUSION_COWORK_SERVICE_KEY` get GET-only scope on `/api/delivery/orders` + `/api/delivery/orders/*` (list/detail/bundle/bundle-file; the storefront delivery card renders from these reads); writes (`POST /approve`) stay user-key territory. Scope pass shows as 404 `not_found` on unknown orders instead of 403. `test_issue_609` service-key expectation aligned to the new contract.
- **#676 (PR #679)**: per-stage retry — `POST /api/runs/{run_id}/stages/{stage_id}/retry` relaunches the SAME run in place: the failed stage + its DAG descendants (computed from workflow edges, not timeline order) re-execute; upstream successes and independent branches replay from the resume snapshot (no double-paid model work). Machine-readable errors (404 `not_found` / 409 `not_terminal` / 409 `stage_not_failed` / 400 `bad_request`); cross-execution attempt index (#182-consistent) kept in `stage_retry_attempts` and stamped onto the retried node's steps with the previous error prepended to `attempt_errors`; run record exposes `stage_retry` + SSE `run_stage_retry`; auth = run-lifecycle scope (identity-service + static service key + user key). Tests `tests/test_issue_676_stage_retry.py` (8 cases).

## v0.5.154 (plan cache + dead-branch pruning + prompt evolution + delivery surface)

- **#656 (PR #669)**: failure taxonomy at failure time + sanitized monthly postmortem — every failed run carries a cause class in its record (requirement_ambiguity / template_gap / model_capability / infra_fault / timeout / quota + unclassified; MAST attribution verdict wins when present, else ordered keyword heuristics on the first failing step's error); `failure_report.py` aggregates run-record JSONL into a sanitized monthly markdown (salted-hash run refs only, never error text or raw ids).
- **#662**: `ai_prompt_evolution` AI node — deterministic prompt gate for candidate prompts: upstream LLM node proposes candidates, the node scores them on fixture sets via the local compactor model (continuous marker/rule recall oracle) and keeps only strict-improvement winners, no LLM judges its own output.
- **#666**: benchmark `wave_parallel` check takes the executions list — leg0 runs with concurrency>=3, leg-1 serializes as baseline; wall-clock flake eliminated (issue #664 closed).
- **#668 (PR #672)**: lead run binding — `POST /api/runs` accepts `lead_id` (validated before start, bound after), `leads.run_id` column + migration, `POST /api/demand/leads/{id}/bind_run`, `GET /api/demand/leads/{id}/run`; pre-execution leads expose run_id as absent.
- **#671 (PR #673)**: artifact bundle on the delivery rail — `BuildArtifactNode` runs the fusion-executor `ArtifactBundleBuilder` and records image tag/digest, manifest_sha256, signature and bundle file pointers into the order artifacts verbatim; `GET /api/delivery/orders/{no}/bundle` + sha256-verified downloads (order + invite-gated paths); orders without a build keep `artifacts.image` absent.
- **dead-branch pruning (opt-in `FUSION_COWORK_PLAN_PRUNE=1`, default OFF, zero behavior change)**: new `trajectory/prune.py` with `prune_unexecuted_steps` — a plan step whose `when` condition is never satisfied anywhere in the source evidence never executed in the trajectory the plan was compiled from (the LLM invented a condition beyond the observed data), so it is dropped deterministically before `plan_to_workflow`. Resolution is mechanical (no LLM): condition var `<source>.<path>` resolved against evidence outputs by node name or instance id, tested with the plan DSL's gte/lte/eq/neq; steps whose source is absent from the evidence or whose condition carries no comparison operator are kept (cannot judge). Wired into `compile_workflow` after extraction. Evidence: fusion-horizon v18 (factory-research/experiments/long-horizon, `results_v18.json`) — 7/25 consensus-plan steps had `gte` thresholds above any reachable upstream score; removing them left strict success (1.00), artifact value and executed-step count identical across all 13 fault seeds — −28% plan size for free (v17 showed raw terminal score is structure-size confounded, so the criterion is per-step condition satisfaction, not value). Tests `tests/test_plan_prune.py` (12 cases: env gate, per-operator satisfaction, source/path-missing kept, instance-id source, idempotency, compile integration on/off).

- **plan cache (opt-in `FUSION_COWORK_PLAN_CACHE=1`, default OFF, zero behavior change)**: in-memory plan library in front of the compile LLM call — `trajectory/plan_cache.py` with `plan_signature` (deterministic sorted multiset of node names in the incoming trajectory; no LLM decides the hit), `plan_covers` integrity gate (every node the cached plan executes must exist in the current evidence vocabulary — a stale plan referencing unknown nodes falls through to full extraction instead of corrupting the run), `PlanLibrary` (hit/miss counters, refuses to store empty plans), and `cached_compile` wired into `compile_workflow` ahead of `extract_plan`: a valid hit pays zero LLM tokens, a miss extracts and stores — but only when `store_ok` (wired to `compile_workflow`'s `run_success`): a plan distilled from a failed run is returned to the caller yet never cached, so one bad run cannot poison every future hit for that signature. Evidence: fusion-horizon v15 (factory-research/experiments/long-horizon, `results_v15.json`) — warm epoch 18/19 signature hits, align tokens 34674→4905 (−86% vs cold epoch) with strict success unchanged on every served task (180/180); the 1 permanent miss re-extracts every time (fail-safe by design, no corrupted plan is ever reused); experiment gate verdict FAIL on the all-hits/zero-align criteria, disclosed (#667) (AWM online mode analog, arXiv 2409.07429). Tests `tests/test_plan_cache.py` (18 cases: signature determinism, coverage gate, env gate variants, hit-skips-extract, default-off always extracts, failed-run plans not stored, two-compile integration).

## v0.5.154 (issue #656 — failure taxonomy at failure time + sanitized monthly postmortem)

- **#656**: every failed run now carries a cause class in its record AT FAILURE TIME (not retro-doc): `engine/failure_taxonomy.py` with the six classes from the issue (requirement_ambiguity / template_gap / model_capability / infra_fault / timeout / quota) + `unclassified`. Deterministic classification (no model decides the tag): MAST attribution (#571) verdict wins when present (cluster→class map), else ordered keyword heuristics on the first failing step's error; default `model_capability` for unrecognized error text, `unclassified` when nothing to read. `WorkflowExecution.failure_tags` assigned in the engine's terminal `finally` (failed runs only; success/cancelled stay untagged), rolled live into the web run record (`failure_tags` at init + on run events + terminal record/result) and classified directly on the wrapper-exception path (engine never ran). `failure_report.py`: pure `aggregate()` over run-record JSONL (month filter UTC, confidential-tenant runs excluded entirely per identity #119) + `render_report()` sanitized markdown — counts/classes/salted-hash run refs only, never error text, params, or raw ids; recurring causes must carry a tracking link (`--link class=URL`) or the report flags `MISSING` (feed loop: template gaps → backlog, capability gaps → trainer#136, infra → supervisor). CLI: `python -m fusion_cowork.failure_report --runs runs.jsonl --month 2026-11 --out report.md`. Tests `tests/test_issue_656_failure_taxonomy.py` (7 cases: engine tagging, MAST precedence, keyword classes, success untagged, aggregation month/confidential filter, sanitization, CLI).

## v0.5.153 (per-stage evidence #650 + multi-repo orchestration spec #653)

- **#650 (PR #657)**: per-stage evidence artifacts — `EvidenceStore` (`fusion_cowork/engine/evidence.py`) stores every successful node output as a content-addressed blob with a sha256 fingerprint + append-only JSONL index; the stage seals right after recording (append-after-seal → `EvidenceSealedError`), raw fetch re-verifies the fingerprint (`EvidenceIntegrityError` on tamper). `WorkflowEngine(evidence_store=...)` seam (None = zero behavior change; `create_web_app` attaches a default store). `decision_gate` transitions without upstream sealed evidence are rejected with an explicit error. API: `GET /api/runs/{id}/evidence` (stages + fingerprints + sealed flag) and `GET /api/runs/{id}/evidence/{evidence_id}/raw` (byte-identical, `X-Evidence-Fingerprint`, 409 `integrity_violation`). Tests `tests/test_issue_650_evidence.py` (21 cases).
- **#653 (PR #661)**: multi-repo orchestration, spec-first behind `FUSION_COWORK_MULTI_REPO=1` (default OFF) — spec `docs/multi-repo-orchestration.md` (repo spec schema `params.repo`, identity-token secrets model, cross-repo artifact waits on DAG edges, per-repo worktree isolation, example 3-repo DAG); runtime `fusion_cowork/engine/multi_repo.py` (admission validation with fail-closed credential-literal rejection, `waits_on_artifact` edge verification, identity `resolve_repo_token` seam, per-repo `repo_timings` aggregation); engine admission gate at execute start. Tests `tests/test_issue_653_multi_repo.py` (10 cases: synthetic 2-repo wait + clean cancel).
- PR note: #659 merged empty (hook pre-created it against the already-merged #650 head); #653 content landed via #661 — no functional difference.

## v0.5.152 (acceptance review fixes: #643/#644/#645 + compile fidelity #646/#649)

- **#643 (PR #647)**: health check upstream probe always failed — `HealthCheck.check_upstream` unpacked `asyncio.open_connection` into 3 targets (it returns `(reader, writer)`), so every probe raised `ValueError` masked as `upstream error: ValueError` and `/health` was permanently `degraded` regardless of upstream state. Unpack fixed; regression test probes a live local `asyncio.start_server` listener asserting `ok: True` (test avoids `server.wait_closed()`, which hangs on Python 3.12 with an immediate-return handler).
- **#644 (PR #651)**: start.sh lifecycle hardening — atomic mkdir single-instance start lock with stale-lock recovery (owner pid gone + 60s age); concurrent starts refused instead of half-booting and dying on `Errno 48`; foreign process holding the HTTP port refused up front with holder pid. `is_running()` no longer trusts stale pid files (dead pid / empty / pid reused by an unrelated process are reported and cleaned). Stop paths log the requester (`do_stop`/`stop_web`: invoking shell pid + parent command; desk rpc handler: `sig= pid= ppid= pgid= sid=`). Web plane (`fusion-cowork web serve :11461`) now lifecycle-managed: started by default with desk RPC (`FUSION_COWORK_START_WEB=0` opts out), auth key generated + persisted 0600 when unset, health-gated startup, covered by status/stop/doctor; registry self-check generalized to service+port (`fusion-cowork-web` checked before web start). Tests `tests/test_issue_644_start_lifecycle.py` (10 cases).
- **#645 (PR #652)**: demand LLM draft arm operator drill path — `POST /api/demand/leads/{lead_id}/draft` runs match (if the lead was never scored) + dual_draft for exactly one lead with zero mailbox involvement, status → `drafted`, making the `drafted→approve`/edit-distance metric path exercisable on demand. Params: `threshold` (default 3.0), `force` (draft parked/no-capability leads anyway), `local_model`, `catalog_path`, `portfolio_links`, `notify`. Already-drafted leads return idempotently; spam/discarded refused 409; both model sides failing is 502 with recorded errors. Shared `draft_one_lead` helper in `demand/draft.py`. Tests `tests/test_issue_645_per_lead_draft.py` (8 cases).
- **#638 compile fidelity round 2 (PRs #646/#649)**: routed ports recorded at runtime, not inferred by the LLM — engine `POST_NODE_EXECUTE` payload carries `input_bindings` (target port → `[source_id, source_output]`, default whole-output edges excluded); `compile.py::steps_from_jsonl` recovers them; `build_evidence`/`extract_plan` propagate recorded bindings onto plan steps deterministically; `plan_to_workflow` emits routed edges from the `inputs` port map (first declared input port default; unknown upstream refs ignored safely).
- Behavior changes: `start.sh start` now also brings up the web plane on :11461 by default (opt-out `FUSION_COWORK_START_WEB=0`); `/health` no longer reports permanent `degraded` when fusion-mlx is healthy; concurrent `start.sh start` invocations are refused with a clear error instead of racing.


## v0.5.151 (issue #623 — English-only source batch 2)

- **#623 (PR #627)**: English-only source batch 2 — ~11.3k unmarked CJK lines across `.py`/`.rs`/`.ts` source remediated. Comments, docstrings, and `logger.*` messages translated to English (issue refs, audit tags, and code identifiers preserved); multi-line LLM prompts converted to parenthesized implicit-concat blocks so each CJK line carries a same-line marker (content byte-identical). User-facing product strings (UI labels, CLI output, exception/`NodeResult` messages, LLM prompt text, aliases, `display_name`/`default_label`) stay Chinese with an `# i18n: user-facing` / `// i18n: user-facing` marker, giving a single grep gate: `python scripts/check_unmarked_cjk.py`-style residual = 0 (marker-aware scanner over .py/.rs/.ts/.tsx excludes vendor/node_modules/dist). 14 test assertions that mirrored translated log/result strings synced to the new English text. Functional CJK data left intact where it is logic, not prose (`.includes('治理')` checks, FORBIDDEN_ZH lists, CJK stopwords as `\uXXXX` escapes, Chinese alias keys). Includes `ruff format` pass + marker re-anchoring after reflow, and merge with #628 (trajectory compile endpoint comments/logs translated, user-facing detail messages marked).

## v0.5.150 (PR #622 — degrade_on_skip graceful degradation)

- **PR #622**: opt-in `NodeConfig.degrade_on_skip` (default OFF, zero behavior change) — when `skip_if` is fully hit because the upstream chain broke (missing outputs), a terminal node with the flag runs anyway on partial inputs instead of skipping itself out of the run. Step tagged `output_data["_degraded"] = <skip_desc>` + summary suffix `(degraded: ...)` so the runs page and downstream condition checks can distinguish partial-input runs. Failed/cancelled/denied paths untouched; permission + HITL gates run normally on the degraded execution (degrade never bypasses approval). Companion to #620; validated in the fusion-horizon long-horizon benchmark (task success 0.375 → 0.875 at ~100 tokens/task). Tests `tests/test_degrade_skip.py` (5 cases).

## v0.5.149 (#617 web state isolation; #618 node repair; #620 condition distillation)

- **#618 (PR #618)**: opt-in `NodeConfig.on_error_repair` (default OFF, zero behavior change) — when a node fails after exhausting its retry budget, the engine makes one LLM call deciding `retry` (re-execute once with LLM-corrected params, re-entering the permission gate), `skip` (mark step SKIPPED and continue), or `abort` (unchanged failure path). Parse/LLM errors fall back to abort (fail-closed); repair is one-shot; decision logged under `[<run_id>] llm_repair:`. Design doc `docs/pr-repair-step.md`; tests `tests/test_repair_step.py` (12 cases).
- **#620 (PR #620)**: condition-extraction layer for trajectory-to-workflow distillation (orchestration flywheel stage 3) — `trajectory/cond_distill.py` with `build_evidence` (ordered node executions → JSON-safe evidence packet), `extract_plan` (one restricted-DSL LLM call compiling `{tool, when}` conditions; model fallback arg > `FUSION_MLX_MODEL` > default), `plan_to_workflow` (linear chain, `when` conditions inverted into native `skip_if` with `negate`); `engine/workflow.py::_skip_if_hit` gains `gte`/`lte` numeric comparisons + `negate` flip (conditions without the new keys evaluate exactly as before). Tests `tests/test_cond_distill.py` (12 cases).
- **#617 (PR #619)**: web state test isolation — `ApprovalJournal` + `RunStateStore` default paths honor `FUSION_COWORK_WEB_DIR` (unset = legacy `~/.fusion-cowork/web`), and a new autouse conftest fixture redirects the web state dir to tmp_path per test. Durable HITL (#463) recovery no longer restores a real machine's stale crashed-run approvals into test clients (observed: 35 leaked approvals). Resolves the audit #617 P2 residual.

## v0.5.148 (issue #614 — office DAG node family)

- **#614 (PR #615)**: new `office` node subpackage — the cowork executor leg of the Agentic Office plan. 4 nodes (`NodeCategory.FUSION_ECOSYSTEM`, registered in `import_all_nodes()`), each a structured office operation against fusion-office office-api (:11492) or the artifacts-engine version chain:
  - `office_spreadsheet` — xlsx validity parse via `POST /v1/xlsx/parse`; invalid workbooks fail visibly (422 → FAILED + error outcome).
  - `office_document` — docx `write` (markdown→docx), `fill` (template + values JSON; `X-Office-Unfilled` leftovers surface in output and map the outcome to `user_edited`), `parse` (docx→blocks).
  - `office_slides` — pptx `parse` and `write` (markdown or ops format, optional base deck for ops mode).
  - `office_artifact` — registers produced content into fusion-artifacts-engine over JSON-RPC (`artifact.create` new chain / `artifact.update` appends a version), `X-API-Key` from `FUSION_ARTIFACTS_API_KEY` when set.
  - Outcome signals (plan §4.1) reported best-effort to office-api `POST /v1/outcomes` with the gateway `rollout_id`: `task_success` / `user_edited` (docx fill leaves unfilled placeholders) / `error`; reporting never fails the node, and no `rollout_id` → no POST.
  - Chinese aliases: 办公文档/文档生成/文档解析、办公表格/表格解析、办公幻灯片/幻灯片生成、成果入库/工件入库.
  - Tests `tests/test_issue_614_office_nodes.py` (17 cases): ASGI stub transports cover all ops + signal mapping + registration; live E2E leg (skips when :11492 down) runs a real xlsx→docx→outcome DAG against the rollout sink; artifact live test gated on `FUSION_ARTIFACTS_API_KEY` (local artifacts-engine fail-closed).

## v0.5.147 (issue #609 — invite token HTTP surface)

- **#609 (PR #611)**: `GenerateInviteNode` (#597) shipped the invite store but no HTTP route could resolve or consume a token — the fusion-site `/invite/[token]` activation page was blocked. New surface:
  - `GET /api/delivery/invites/{token}` — peek (non-consuming): `{token_status, ttl_hours, expires_at, order{order_no,title,stage,repo}}`; 404 `unknown_token` / `token_unavailable` (used/expired); logs at most a 6-char token prefix.
  - `POST /api/delivery/invites/{token}/consume` — atomic single-use consume (`consumed:true`), same shape.
  - `OrderStore.peek_invite(token)` — hash-only lookup joining `invite_tokens` to `orders`; plaintext token never touches storage or logs.
  - `consume_invite` hardened to a single conditional `UPDATE ... WHERE used_at=0` + rowcount check — closes the concurrent double-consume race (schema stores unconsumed as 0, not NULL).
  - Service-key scope (#565) extended to `/api/delivery/invites` so the site BFF can drive activation; still 403 on all other surfaces.
  - Tests: `tests/test_issue_609_invite_surface.py` — 12 cases (peek/consume lifecycle, hashed-at-rest DB check, service-key scope boundaries, log hygiene).

## v0.5.146 (issue #608 — demand-mail-rail scheduled workflow + pipeline run-now)

- **#608 (PR #610)**: the demand mail rail nodes + API (#585-#588/#595) are now wired into a runnable pipeline:
  - `demand-mail-rail` workflow definition (poll_qq_imap -> normalize_lead -> match threshold 3.0 -> dual_draft) seeded **idempotently at app build** — an existing def file wins, operator edits survive restarts.
  - Hourly cron task (`0 * * * *`) created on first serve from a FastAPI startup hook that runs after persisted-task restore, keyed on `workflow_id` — restarts never duplicate; a restored task gets its executor re-bound, lifting the P1-12 auto-pause (user-paused tasks stay paused).
  - `TaskScheduler.run_task_now()` + `POST /api/scheduler/tasks/{id}/run-now` — immediate execution with the same run_count/last_run/fail-threshold bookkeeping as a cron fire; paused/failed → 409, unknown → 404.
  - DemandPage pipeline tab: next/last run times, run/fail counters, Run now + Pause/Resume per task.
  - Acceptance: the rail runs end-to-end with zero LLM calls when no new mail (poll fails fast under `continue_on_error`, rest no-ops on empty store). Tests `tests/test_issue_608_demand_mail_rail.py` (7 cases).
  - Also fixes the pre-existing `test_issue_585` no-credentials case on operator machines where the #595 env file re-seeds process env.

## v0.5.145 (issue #605 — demand direct-ingest endpoint for fusion-site)

- **#605 (PR #606)**: `POST /api/demand/leads` — the direct-ingest channel from the #595 closing contract, unblocking fusion-site#141 (E1: intake form produces a `direct` lead visible in the cowork demand inbox):
  - Body `{source: "direct", external_id, title, description, budget_hint?, skills?, client_meta?}`; `external_id` is the intake flow_id. Dedup on the existing `idx_leads_external(source, external_id)` unique index — duplicate POST returns the existing lead with **200** (`duplicate: true`, stored row never mutated), new lead **201** with `{lead_id, status, matched_capabilities, match_score}`.
  - Same normalize + match stage as mailbox leads: rule spam markers from `classify_rules` (spam filtering stays in the normalize stage), then `match_lead` against the versioned catalog — status `matched`/`parked`/`spam` with `matched_capabilities` + `match_score` stored and echoed. Zero LLM calls in the web plane (`extraction="rules"`), consistent with #595.
  - No network in the request path + catalog seed fallback (same as `GET /api/demand/catalog`) → the fire-and-forget fusion-site caller can never hang.
  - Validations 400: `source != "direct"`, missing `external_id`, empty `title`/`description`; `skills`/`client_meta` sanitized to store limits.
  - Tests `tests/test_issue_605_direct_ingest.py` (6 cases: 201 matched + inbox visibility, 200 dedup without mutation, 400 validation matrix, spam marked not matched, skills/meta persisted, auth required); full suite 3431 tests, 0 failures.

## v0.5.144 (issues #596/#597 — demand operator GUI + factory delivery rail)

- **#596 (PR #602)**: demand operator GUI — new `#/demand` page (`web/src/pages/DemandPage.tsx`) with four tabs wired to the #595 API:
  - **Inbox**: metrics strip + status filter + lead list; dual-draft review with approve A / approve B / edit / discard, and "human sends on the original channel" hints (system never sends).
  - **Catalog**: editable `price_cny`/`enabled` per capability, version auto-bump display, save re-scores parked leads server-side.
  - **Settings**: QQ IMAP config form (authcode write-only, test connection) + read-only model routing card.
  - **Pipeline**: read-only scheduler task/runs view deep-linking `#/runs/<id>`.
  - `web/src/api.ts` demand endpoints + types; manifest `pages` entry; `web/tests/demand596.test.ts` (bun test 166 passing).

- **#597 (PR #603)**: factory delivery rail — demand pipeline (won lead) now flows into delivery with a strict human-gate state machine:
  - **OrderStore** (`fusion_cowork/delivery/store.py`): SQLite, restart-safe, idempotent. ORD-YYYY-NNN orders keyed per lead (one per lead, rerun returns existing). Strict S0-S7 ladder (`created → sow_draft → sow_gate → tad_draft → tad_gate → test_report → acceptance → closed`) — `advance_stage` moves exactly one step; machine nodes write drafts and park on gates; only the web approve route advances out of a gate. Single-use invite tokens (sha256 stored, 72h expiry, plaintext returned once). Issue cache with `sla-24h`/`sla-72h` overdue scan (flagged once). Tamper-evident sha256 audit chain (`audit_verify`) over every gate transition and repo action.
  - **Nodes** (`fusion_cowork/delivery/nodes.py`, 77 → 82 node classes): `create_order` (won lead → order), `scaffold_repo` (private repo per order via gh CLI — token from env only, never logged; "already exists"/422 tolerated so reruns are idempotent), `draft_sow` (deterministic template fill, no re-draft past the gate), `generate_invite` (token + message draft for the human to send — system never sends), `sync_issues` (hourly issue pull + SLA overdue WARNING, source factory/delivery).
  - **Web API**: `GET /api/delivery/orders` (stage filter), `GET /api/delivery/orders/{order_no}` (with `audit_chain_ok`), `POST /api/delivery/orders/{order_no}/approve` — the only human gate-advance path; optional `delivery_db_path` seam.
  - Tests `tests/test_issue_597_delivery_rail.py` (11 cases: state-machine idempotency + no-skip ladder, fake-gh scaffold idempotency + 422 race, GH_TOKEN never in payload/audit, SOW gate parking, invite hash-only/single-use/expiry, SLA one-cycle flag, audit tamper detection). Full suite 3425 tests, 0 failures.

## v0.5.143 (issue #595 — demand engine web API: leads / metrics / catalog / settings)

- **#595 (PR #600)**: `/api/demand/*` surface in `web_api.py` (user-key territory, zero LLM calls — models stay behind gateway :11432; mail content echoed only as `LeadStore` persists it):
  - **Leads**: `GET /api/demand/leads?status=&limit=` (newest first, limit clamped 1..500), `GET /api/demand/leads/{id}` (full record incl. drafts + draft_meta, 404 unknown), `POST /api/demand/leads/{id}/approve` (`{pick: "a"|"b", text?}` — 409 unless `drafted`, 400 bad pick; edited text stored as `draft_final` + `draft_edit_distance` = 1 − difflib ratio vs picked draft), `POST /api/demand/leads/{id}/discard` (optional reason).
  - **Metrics**: `GET /api/demand/metrics` — `LeadStore.metrics()` proxy.
  - **Catalog**: `GET /api/demand/catalog` (runtime file, seed fallback) / `PUT` — validates version + non-empty capabilities, same-version saves auto-bump (`2` → `2.1`), atomic write to the runtime path (never the in-repo seed), re-runs `match_lead` for all parked leads and stamps the new `catalog_version`, returns `{version, previous_version, parked_re_scored}`.
  - **Settings** (QQ IMAP): `GET` (host/port/user/folder, `password_present` flag only, env path, last test result, UID cursor) / `PUT` (password write-only, empty keeps stored; env file written 0600) / `POST /api/demand/settings/test` (read-only EXAMINE connect → ok/latency_ms/cursor, never logs secrets).
  - Support: `demand/store.py` `draft_final` + `discard_reason` columns (schema + `_migrate`); new `demand/settings.py` env-file layer (`~/.fusion-cowork/demand_imap.env`, `FUSION_COWORK_DEMAND_IMAP_ENV` override, process env keeps priority — `ImapConfig.from_env` loads the file); `demand/catalog.py` `runtime_catalog_path()` + atomic `save_catalog()`; `create_web_app` seams `demand_db_path` / `demand_catalog_path`. Tests `tests/test_issue_595_demand_api.py` (14 cases); full suite 3413 tests, 0 failures.

## v0.5.142 (issue #594 — RunGate admission-time reservation closes same-key race)

- **#594 (PR #598)**: a run admitted as `running` did not actually hold its per-key concurrency slot until the spawned `_execute` task reached `gate.acquire()` — between `create_task` and first scheduling, a later same-key run probed the gate unsaturated and was also admitted `running`, violating the per-key cap. Fix: admission-time reservation —
  - `RunGate` (`engine/run_gate.py`): lazy per-key semaphores replaced with plain counters (`_global_running` / `_key_running`); probe+reserve atomic on the single event loop (no await between them). `try_reserve(key)` takes the slot synchronously; `acquire_reserved(key)` polls (0.05s) until a slot frees; `acquire(key)` kept as back-compat entry; `release()` clamps at zero; `status()` keeps the `running_by_key` API.
  - `web_api.runs_start`: reserves the slot at admission (`gate_reserved` on the record); record status is `queued` when reservation fails instead of `running`. `_execute` skips re-acquire for reserved runs; resume/derive paths keep the existing acquire-then-run flow; slot released in the existing `finally`.
  - Tests `tests/test_issue_594_rungate_admission.py` (8 cases: per-key atomicity, global cap, acquire/reserve parity, release clamp, wait-after-release, disabled gate, 5-run same-key burst = exactly one running + rest queued + FIFO drain, slot released on completion); probe node re-registered defensively in the fixture (other test files clear `NodeRegistry` without restore). Full suite 3392 tests, 0 failures.

## v0.5.141 (issues #585-#588 — demand engine M1 mail rail: poll / normalize / match / dual-draft)

- **#585-#588 (PR #589)**: unified Lead pipeline (adapters -> normalize -> match -> draft) as four scheduler-driven nodes over one SQLite store (`fusion_cowork/demand/`):
  - **#585 `poll_qq_imap`**: read-only QQ mail IMAP poll (`BODY.PEEK`, EXAMINE-only select) — per-folder UID cursor in `poll_state` (restart never re-emits), Message-ID dedupe incl. synthetic-id fallback and same-batch/cross-UID duplicates, HTML stripped to plain text, attachments never decoded, password env-only and never in errors.
  - **#586 `normalize_lead`**: raw mail -> unified Lead schema via the local model (fixed prompt + JSON validation) with a deterministic rule fallback on any model failure (node never fails on model-down); platform-id extraction tolerant of punctuation; spam marked, never deleted, excluded from matching.
  - **#587 `match`**: pure-code Lead x capability-catalog scoring (keyword/skill tables + budget-range fit, no LLM per Rule 5); catalog is a versioned JSON file (seed frozen 2026-11-20: RAG 2000 / voice 3500 / extraction 1800 / DAG 2500 / video 4000 / doc 1500 CNY); version bump re-scores the backlog; below-threshold leads parked with best score kept, never dropped; catalog version recorded per row.
  - **#588 `dual_draft`**: draft_a (local gateway model) + draft_b (cloud GLM-5, `FUSION_GLM_API_KEY` optional) per matched lead — fixed proposal template, client brief embedded as JSON-quoted untrusted data with instruction-like lines stripped (prompt injection cannot alter price or policy), catalog-quoted price, no off-platform contact info, per-slot error tolerance, restart-safe re-run, drafts stored only (nothing is ever sent), optional ntfy ping; `LeadStore.metrics()` exposes A/B pick rates, avg edit distance, per-capability win rate.
  - All four registered via `nodes/demand/demand_nodes.py` in `_NODE_MODULES` (73 -> 77 node classes). Tests `tests/test_issue_585..588_*.py` (46 cases: FakeIMAP4SSL protocol stand-in, golden platform fixtures, scoring matrix, E2E draft + injection + metrics).

## v0.5.140 (issue #580 — worktree isolation safety: ownership-proof delete + untrusted-source gate + merge-back)

- **#580 (PR #583)**: the three non-negotiable safety pieces from the paseo analysis design inputs land on the existing `worktree` node / `WorktreeManager`:
  - **Ownership-proof deletion**: `create` writes a `.fusion-worktree.json` marker (name/branch/repo_root/created_at/trust state, atomic tmp+replace); `remove` requires the marker with matching name **and** a `git worktree list --porcelain` cross-check — the old path-tail matching fallback is removed, unowned directories are never deleted (`force` only passes git `--force`).
  - **Untrusted-source gate**: `create(source_repo=...)` marks the worktree `untrusted_source` when the source differs from the repo's own `origin` remote; `exec_in` is blocked until explicitly trusted via the `trust_source` node param or `WorktreeManager.mark_trusted()` (persisted in the marker). Own-origin sources pass through untouched.
  - **Merge-back never occupies the agent worktree**: new `merge_back` action + `WorktreeManager.merge_back()` runs the merge in the base repo's main worktree (never inside the agent worktree), checks out the target branch and restores the original branch in `finally`, refuses a dirty base tree (`git status --porcelain`), and `git merge --abort`s on failure.
  - `worktree` classified HIGH_RISK (arbitrary exec + destructive remove, same exposure class as `shell_exec`). Tests `tests/test_issue_580_worktree_safety.py` (16 cases, real git repos in tmp_path, zero network). Items 4-6 (auto-archive guard, placeholder auto-rename, git priority scheduler) remain design-input in #580.

## v0.5.139 (issue #579 — steer/interrupt directive modes + at-least-once finish notifications)

- **#579 (PR #581)**: run directives gain a dual delivery mode — `mode: "steer"` (default, unchanged: applies at the next node boundary, in-flight attempt completes untouched) vs `mode: "interrupt"` (in-flight node attempts are cancelled and voided at the boundary, an audit marker step with `user_correction=True` is recorded, the directive applies in FIFO admission order alongside any older queued directives, and voided nodes re-run in the next wave with the instruction merged). An interrupt never overtakes an older queued directive — admission-order invariant holds at the interrupt boundary. Interrupt events are consumed at the boundary (engine `_interrupt_events` cleaned up at execute end and after consumption).
- **At-least-once finish notifications**: new `server/push.py` `ReliableEgress` durable outbox — persist-before-ack enqueue (atomic tmp+`os.replace`), `flush_pending()` retries until 2xx and bumps `attempts`; crash between delivery and mark duplicates the delivery (documented at-least-once, not exactly-once). Opt-in via `FUSION_COWORK_PUSH_AT_LEAST_ONCE=1` + `FUSION_COWORK_PUSH_WEBHOOK_URL` (+ optional `FUSION_COWORK_PUSH_OUTBOX_PATH`, default `~/.fusion-cowork/web/push_outbox.json`); `RunRegistry` enqueues `node_finished` on node-end events and `run_finished` on the terminal path, flushes via scheduled task, and recovers pending records at startup (`_recover_runs`).
- **py3.11 cancellation fix (CI shard hang)**: `asyncio.wait_for` on py3.11 swallows `CancelledError` when the inner future completes in the same tick as the outer cancel (`wait_for` returns the result instead of raising) — a run task cancelled exactly as a HITL gate resolved escaped cancellation, parked in a fresh 1800s `_hitl_await`, and pytest-asyncio's `_cancel_all_tasks` gather pended forever. `_hitl_await` now waits on the pause event via a 50ms sleep poll against the deadline (cancellation lands on sleep; `TimeoutError` semantics unchanged), and the kernel `HumanGate.wait` call runs in a cowork-owned task with a poll loop + explicit inner cancel (harness `human_gate.wait` has the same internal `wait_for` swallow). `tests/test_issue_489_rewind_deploy.py` uses the context-manager `TestClient` (un-entered clients open a fresh per-request event loop that cancels background run tasks) and waits for the resumed run to reach terminal state before forcing a running status. Tests `tests/test_issue_579_steer_interrupt.py` (10 cases); full suite green on 3.11/3.12/3.13.

## v0.5.138 (issues #570/#571/#572 — harness sandbox backend + MAST failure attribution + journal hygiene)

- **#570 (PR #574)**: sandbox runner selection routed through harness `executor_backend.select_sandbox_runner` — `FUSION_SANDBOX_BACKEND=fusion_executor` opts impl-node execution into `FusionExecutorBackend` (native sandbox + Git snapshot/rollback); unset or unavailable backend falls back to the current runner (default path zero behavior change). Per-cwd singleton cache (`get_sandbox_runner(cwd)`) so permission-gate policy builds don't create a new backend per tool call and overwrite snapshot state; `reset_sandbox_runner_cache()` for tests/config changes. Engine snapshot before node execution + rollback after final failure when a fusion_executor backend is active (errors logged, never block execution). `build_sandbox_policy()` is now the sole production caller of `kernel_sandbox_policy`. Tests `tests/test_issue_570_sandbox_backend.py` (10 cases).
- **#571 (PR #577)**: MAST failure attribution on the DAG node failure path (fusion-harness `failure_attribution.FailureAnalyzer`), opt-in `FUSION_COWORK_FAILURE_ATTRIBUTION=1` (default off = zero behavior change). On node failure, `attribute_node_failure()` builds kernel records from completed steps + the failing node's error and returns the first verdict (mode/cluster/confidence/evidence); verdict lands on the failed node's `data.attribution`, the execution (`execution.attribution`, first failure wins), and the web run record (live event + terminal result paths). Spec-class failures (cluster `specification_system_design` — unclear goal / ambiguous task / no objective) skip business-failure retries: retry budget not burned, verdict routed to QA/rework instead. Tests `tests/test_issue_571_failure_attribution.py` (7 cases).
- **#572 (PR #573)**: approval-journal ghost rows in `/api/permissions/pending` — rows whose run record is gone entirely are now dropped alongside the existing empty-`run_id` and terminal-run drops (records durable since #399, so absence means the run is unrecoverable and the approval can never be woken or resolved). Tests updated in `tests/test_issue_497_journal_hygiene.py` + `tests/test_issue_463_durable_hitl.py`.
- **CI pin fix (PR #576)**: `tests/test_issue_533_comm_bus.py` kernel `MSG_TYPES` pin updated for fusion-harness 0.29.0 (new `destructive_gate` member, ApprovalGate operator-inbox kind, consumed via #554); `orchestrator/comm.py` module ruling updated to match.

## v0.5.137 (issue #565 — service credential path for storefront bff engine calls)

- **#565 (PR #567)**: dedicated service-to-service key for the fusion-site storefront bff calling the engine web API — `FUSION_COWORK_SERVICE_KEY` (both sides' env) accepted alongside the static env key + gateway-issued `fm-` module key (`check_static_key` key_id `"service"`, permissions `["runs"]`, counts toward `auth_configured()`); scope enforced in `_auth_middleware` — service key valid only on `/api/runs*` (create/poll/resume-from/cancel/directive), any other `/api/*` path returns `403 {"error":{"code":"forbidden"}}`; user keys unchanged (full reach), `/health` stays open. New `docs/engine-service-contract.md` — credential provisioning, endpoint map (POST /api/runs with seeded `workflow_id` e.g. `product_lifecycle_agents` + `inputs`, GET poll with per-step evidence, resume-from body `{"node_id": ...}`), minimal httpx bff flow, failure semantics (401/403/HITL pause/crashed-run recovery). `docs/api-reference.md` resume-from body corrected `step_id` → `node_id`. Tests `tests/test_issue_565_service_key.py` (13 cases: key ids, absent env, auth_configured, run create/poll 202/200, out-of-scope 403 matrix, resume-from route in scope, invalid 401, user-key no-regression, /health open).

## v0.5.136 (issue #563 — kernel vocabulary wiring: HITL marker re-delivery + model_tier + fan-out bounds)

- **#563 (PR #564)**: companion adoption to #558 against fusion-harness 0.27.0 (#141/#142/#145 tier vocabulary + #125/#124 constants):
  - **HITL restart re-delivery (#125 companion)**: after a SIGKILL mid-HITL-wait the kernel HumanGate queue keeps the pending question on disk; new `WorkflowEngine.hitl_recover(exec_id)` surfaces it read-only and verifies the `awaiting_human` checkpoint marker against the kernel CheckpointStore (when wired). The resume path (`_hitl_await`) rebinds the original pending question for the same node instead of asking a duplicate — resolve against the original wakes the resumed run (single-winner semantics preserved). `runs_get` exposes `hitl_recover` on running records whose engine memory is empty after a crash.
  - **model_tier vocabulary (#141)**: `workflow_ladder` workers accept an optional `model_tier` hint validated client-side against kernel `VALID_MODEL_TIERS` (''/cheap/strong) for every stage UPFRONT before any dispatch — invalid tier = typed error, no partial fan-out; valid tiers pass through `SubagentSpec.metadata` and ride the stage report.
  - **node-level fan-out bounds (#124)**: `workflow_ladder` pre-validates per-stage worker counts before dispatch — above `FANOUT_HARD_MAX` (20) the node fails with a typed error; above `FANOUT_COMPLEX_MAX` (15) the kernel `TOKEN_MULTIPLIER_WARNING` rides the stage report (`warnings` field, kernel wording).
  - Pin suite `tests/test_issue_563_kernel_vocab.py` (13 cases).

## v0.5.135 (issue #558 — P-series knobs complete: phase evaluator + handoff attribution + duplicate work)

- **#558 (PR #561)**: items 2-4 shipped with fusion-harness 0.26.0 on PyPI (harness#140 closed); slice 1 (items 1+5) landed in v0.5.134. All opt-in, defaults = current behavior:
  - **#133 phase evaluator**: `workflow_ladder` gains `phase_evaluator` param (default false) — deterministic checks between member phases (empty results / all-failed phase) block the phase via kernel `ParallelTeam` (survivors marked "blocked", `team_evaluator_block` emitted); stage reports gain `blocked` counter; blocked members never feed ladder propagation, so error compounding between stages stops.
  - **#132 handoff attribution**: terminal failed runs attach `failure_attribution` (`handoff_candidates` A→B edges / `decisive_moment` / `responsible_agent`) via kernel `FailureAnalyzer` deterministic keyword heuristics — no model call, no replay; only failed steps carry "error" events so the repeated-tool-call heuristic stays silent on normal DAG steps. RunViewPage renders the candidates.
  - **#134 duplicate work**: `FUSION_COWORK_TEAM_DUPLICATE_THRESHOLD` (int ≥ 2, default off) wires `TeamRuntime` duplicate detection in `SpaceKernelPlane`; `team_duplicate_work` events captured per space via minimal bus adapter (bounded 100/space) + warning logs.
  - Pin suite `tests/test_issue_558_p_series.py` grown to 22 cases.

## v0.5.134 (issue #558 — P-series kernel knobs, slice 1: durable HITL + fanout)

- **#558 (PR #559)**: adopts fusion-harness P-series knobs items 1+5 (0.25.0-capable); items 2-4 (phase_evaluator / handoff attribution / duplicate_threshold) wait on harness 0.26.0 PyPI release (dahai80/fusion-harness#140):
  - **#125 durable HITL pauses**: `WorkflowEngine` builds its lazy kernel `HumanGate` with `checkpoint_ref=KernelCheckpointBinder.store` when kernel checkpoints are wired — pending HITL questions mirror as `awaiting_human` checkpoint entries (session = run id) and update on resolve, so approvals survive process restarts and can be re-delivered after a DAG restart. Unwired binder = plain gate (JSON queue only), zero behavior change. New `KernelCheckpointBinder.store` accessor; gate construction deduped into `_build_kernel_gate` (shared by `_hitl_gate_ask` + `_ensure_kernel_gate`).
  - **#124 fan-out ladder**: `SpaceKernelPlane` evaluates roster size against kernel `FANOUT_*` bands at runtime spawn — non-fatal warnings logged + surfaced per space on `plane._fanout_warnings`, cleared when the roster returns in-band.
  - Housekeeping: chaos s3 test falls back to `fusion_harness.policies` for `Deadline`/`RetryPolicy` (demoted from harness root exports in 1c779ef).
  - Pin suite `tests/test_issue_558_p_series.py` (9 cases).

## v0.5.133 (issue #554 — kernel destructive_gate + artifact_scan + json_repair wiring)

- **#554 (PR #556)**: adoption-audit mechanisms from fusion-harness v0.20–0.22 now wired into cowork node execution and load paths, via thin adapter `engine/kernel_gates.py` (decision semantics stay in the kernel; cowork keeps consumer wiring):
  - **destructive_gate**: `ApprovalGate.classify` (kernel table + name tokens delete/remove/drop/purge/...) runs in `PermissionManager.check` for non-HIGH-RISK names — destructive classification routes into the existing `_check_high_risk_guard` HITL park; approval mints a single-redemption kernel token (`apt_...`, idempotent issue, replay rejected) recorded in run state. Zero behavior change by default: every existing node the kernel classifies destructive is already in `HIGH_RISK_NODES`/`HITL_GATE_TOOLS` (asserted by test). `KernelPermissionBridge` forwards explicit cowork deny rules as kernel `permission_engine` denies before the human gate.
  - **sandbox fail-closed**: `FUSION_COWORK_SANDBOX_TOOLS` (comma-separated node names) maps tools to kernel `ExecutionTier.SANDBOX`; with no runner wired (`FUSION_COWORK_SANDBOX_RUNNER=1` opts in to the reference macOS `sandbox-exec` runner) the check denies before approve rules — approvals cannot bypass. Unset = no tier mapping, zero behavior change. Explicit env mapping only — risk-score auto-tier was rejected to keep the #73 guard path intact.
  - **artifact_scan**: skill-pack load (`skills/persistence.list_skill_packs`), memory-retrieve blocks (`MemoryRetrieveNode`), and approval-journal decision replay scan text through kernel `scan_artifact` (prompt-injection/credential-leak rules); hits are quarantined (`ArtifactQuarantine`, path `FUSION_COWORK_ARTIFACT_QUARANTINE`, default `~/.fusion-cowork/web/artifact_quarantine.json`) and skipped/fail-closed rather than loaded or replayed.
  - **json_repair**: LLM output parsing in AI nodes (classify/summarize/rename) and `NLWorkflowGenerator` routes through `parse_llm_json` — strict parse first, then the kernel deterministic repair ladder (fences/balanced extract/quotes/trailing commas/truncated close); unrepaired input raises typed `JSONRepairError` (existing fallbacks unchanged). Repair count is tracked per node step (contextvar bucket) and emitted in `dag_node_finished` telemetry payload + run-API step dict (`json_repairs`).
  - Pin suite `tests/test_issue_554_kernel_wiring.py` (25 cases): classification + zero-new-gate invariant, park→approve token grant / deny→FAILED, sandbox fail-closed with approval, bridge deny-before-human, poisoned skill pack + journal replay isolation, repair ladder + telemetry count.

## v0.5.132 (issue #545 — DAG run/node telemetry, flywheel Loop D foundation)

- **#545 (PR #552)**: workflow engine emits DAG execution telemetry into `fusion_ops.ops_events` via `fusion_core.ops.OpsEmitter` — `dag_run_started`/`dag_run_finished` (outcome, total `latency_ms`, definition hash) + `dag_node_started`/`dag_node_finished` (node type, `duration_ms`, attempt count). Stable failure signature `node_type:ErrorClass` (no message text) = mined_issues cluster key; repeated failing nodes group across runs. Node inputs/outputs never emitted (tenant data red line); only sha256 of canonical definition (node types + edge topology, instance-id free). Opt-in `FUSION_OPS_DSN` (unset = zero behavior change); emit never blocks (drop + counter). Pin suite `tests/test_issue_545_ops_telemetry.py` (19 cases).

## v0.5.131 (issues #549/#544 — runs API HITL marker hygiene + IDOR regression matrix)

- **#549 (PR #550)**: `runs_get` mutated the shared run-registry record dict on mid-run GETs (`hitl_pending`/`hitl_deadline`/`awaiting_human`/`awaiting_node`); those keys survived into terminal responses so a successful run kept reporting `hitl_pending: true`. Terminal responses now pop all four markers. Pin suite `tests/test_issue_549_stale_hitl.py`.
- **#544 (PR #550)**: IDOR regression matrix for the module api-key chain — `tests/test_issue_544_idor_matrix.py` covers workflows/runs/artifacts/run events/scheduler tasks x foreign api-key / foreign user JWT / no auth / revoked api-key; every cell must be 401/403/404, never 2xx with foreign data. Auth stays centralized in `_auth_middleware` (single module key = admin, no per-endpoint bypass surface).

## v0.5.130 (issue #527 — HITL approval gate on the shared kernel HumanGate contract)

- **Kernel queue wiring (#527, PR #547)**: the workflow-engine HITL park point now asks a `fusion_harness.HumanGate` question — `ask(session_id=run_id, policy="block", ttl_s=<engine deadline>, requester="workflow_engine", payload=sanitized gate input)` — and the parked loop blocks on kernel `wait()`; the approval queue is the shared kernel contract, not a cowork-local mechanism
- **Single-winner approver side**: `resolve_hitl` routes through kernel `resolve()` — concurrent/duplicate confirms get `resolved=False` (reason answered/cancelled/expired) instead of silently overwriting the recorded decision; out-of-band kernel resolves are adopted by the engine (approved/once) with the #453 pause-event invariant preserved
- **ttl expiry replaces ad-hoc pending accumulation**: `ttl_s` carries the deadline into the kernel queue (lazy expiry); engine timeout auto-deny, `hitl_timeout` hook and `COMPLETED_WITH_DENIALS` terminal semantics unchanged (#187)
- **Approval-routing policy stays cowork**: guard verdicts, HITL_GATE_TOOLS one-shot gate decisions, approval journal replay (#463/#507), once-grants, param overrides, batch verdicts, revision loop — untouched; kernel contract is queue semantics only, as specified in #527
- **W8 bridges**: engine resume/cancel cancel the pending kernel question so the parked wait wakes and re-asks without synthesizing a decision (#445 semantics)
- **Seam**: `WorkflowEngine(hitl_gate=...)` injection + `FUSION_COWORK_HITL_GATE_DIR` (default `~/.fusion-cowork/hitl_gate`; test conftest pins the suite to a tmp dir); verified by `tests/test_issue_527_hitl_humangate.py` (8 cases) plus the full HITL regression batch

## v0.5.129 (issue #533 — K4 Phase B: orchestrator kernel convergence)

- #533 item 1 (#539): `orchestrator/comm.py` MessageBus ruled **kernel-verified DIVERGENT-BY-DESIGN** — kernel mailbox is member-scoped (closed `MSG_TYPES`, durable state_dir persistence); cowork bus stays the open in-process pub/sub transport (arbitrary topics/payloads, `*` broadcast, E-6 `MessageDeliveryError` + dropped audit). Pin suite `tests/test_issue_533_comm_bus.py`.
- #533 item 2 (#540): `orchestrator/role_registry.py` — `BusinessRole` composes a kernel `TeamMember`; `role_id`/`executor`/`duties` become derived properties (single member-spec representation); registry stays authoritative for cowork-only `acceptor`/`deliverables`. Pin suite `tests/test_issue_533_role_registry.py`.
- #533 item 3 (#541): `orchestrator/runner_pool.py` — the #494 Part B `run_member` divergence explicitly re-ratified against the kernel roadmap 裁决: kernel `run_member` = LLM-subagent mechanism (space plane #496, `teams.run_member` node); RunnerPool = workflow dispatch with durable at-least-once mailbox semantics. Pin suite `tests/test_issue_533_runner_pool.py`.
- #533 item 4 (#542): task lifecycle converged onto the kernel `TeamTask` state machine — new `orchestrator/task_lifecycle.py` derives `TASK_TRANSITIONS` from the kernel table (+ documented failed/skipped/rework extensions), all AgentTask status writes guarded (`TaskTransitionError` on illegal), kernel-style compare-and-set `claim_task` wired into both execution entries. Fixes silent re-execution of the completed planner task across `execute_plan` re-invocations. Pin suite `tests/test_issue_533_task_lifecycle.py`.
- #533 item 5: `orchestrator/trajectory_writer.py` verified unchanged (kernel trajectory schema wiring from #520 intact).
- Hard gates held throughout: audit suites (`test_audit_fixes_0912.py`, `test_stage6_medium_low.py`, `test_concurrency_stage4.py`) green unmodified; no web_api/desk_rpc/cli behavior change.

## v0.5.128 (issue #524 — kernel SandboxRunner/CodeExecutor conformance)

- **K4 substrate conformance (#524, PR #536)**: cowork executors now satisfy the fusion-harness sandbox contracts — `PythonREPLNode` and `ShellExecNode` implement the kernel `SandboxRunner` protocol at the PROCESS tier (`prepare()` / `run()` / `teardown()` lifecycle, structured result), and `PluginSandbox` implements the SANDBOX tier via the shared helpers in `fusion_cowork/security/kernel_sandbox.py`
- **Kernel CodeExecutor**: new `PythonREPLCodeExecutor` implements the kernel `CodeExecutor` protocol — synchronous subprocess execution with result-variable round-trip and stdout capture, so the kernel can execute Python through cowork's REPL contract
- **No behavior change**: existing node execution paths, permission gating and HIGH_RISK classification untouched; the conformance layer is additive and verified by 41 new protocol conformance tests (`tests/test_issue_524_kernel_sandbox_conformance.py`)

## v0.5.127 (issue #523 — K4 :11442 product-level gate)

- **K4 Phase A closeout (#523, PR #534)**: the roadmap's "grep `:11442` only product call sites remain" exit criterion is now a permanent CI gate — `tests/test_issue_523_product_level_11442.py` fails on any new `:11442` reference in `fusion_cowork/` unless the file is classified in `_CLASSIFIED_SITES` with a product-level rationale
- **Classification durability**: each allowlisted site must keep its `# product-level call (roadmap §6)` in-code annotation, and pruned sites must be removed from the allowlist — the list mirrors reality, the 2026-11-18 audit's raw-grep false positives cannot recur
- **Test-only change**: no product code touched; the 5 re-flagged sites verified product-level per the #494 Part C classification (agent-studio-side entities with no in-process kernel counterpart). Phase B (orchestrator kernel convergence) tracked in #533

## v0.5.126 (issue #522 — budget funnel duck-type)

- **BudgetTracker duck-type (#522, PR #531)**: `BudgetTracker` now satisfies the kernel funnel budget duck-type — public `is_exceeded(graph_id="")` (enforce-aware) and `spent_tokens` attribute matching `funnels._budget_exceeded` / budget-stage `getattr` consumers; USD cost dimension kept additive
- **Private reach-through removed**: the workflow HI-19 budget check uses the public `is_exceeded()` / `record` / `max_budget_usd` accessors instead of `_record.cost_usd` / `_enforce` / `_max_budget_usd`; behavior unchanged
- **ApprovalJournal store_root (#531 drive-by)**: the journal DB now honors `store_root` (`<store_root>/approval_journal.db`, same pattern as `run_states.db`) instead of always defaulting to the global `~/.fusion-cowork/web/approval_journal.db`; prod path unchanged, stale-row leakage into isolated tests fixed
- **CI flake fix**: HITL email opt-in test replaces fixed sleeps with a poll loop (daemon-thread send timing under CI load on py3.13 shards)

## v0.5.125 (issue #520 — kernel trajectory schema)

- **K3 closeout (#520, PR #528)**: cowork trajectory writers emit the kernel `fusion_harness.trajectory` TrajectoryRecord schema — the local `TrajectoryEvent` dataclass is removed, `fusion_cowork` now contains zero local trajectory schema; `~/.fusion/trajectories/cowork/` destination, rotation and retention behavior unchanged
- **Semantic event preservation**: every cowork event (14 HookEvent values + directive / plan_retrospective / task_step / task_acceptance) maps to the nearest kernel normative event with the semantic name kept in `payload.legacy_event`, mirroring the kernel reader's legacy convention
- **Graceful degradation**: bare installs without the [plugins] extra disable trajectory recording with a one-time actionable WARNING instead of writing a non-kernel schema (issue #196 precedent)
- **Reader back-compat**: plan retrospective / task step readers accept both kernel-shaped lines (ts ms) and pre-#520 legacy lines (ts seconds), ts normalized to seconds at the boundary so `after_ts` watermarks keep their unit
- **Round trip verified**: cowork-written trajectories load via kernel `TrajectoryReader` (`test_kernel_roundtrip`); all trajectory tests migrated, full suite green

## v0.5.124 (issue #517 — decision_gate node)

- **Typed-decision lane (#517, PR #525)**: new ecosystem node `decision_gate` (aliases 决策门/智能决策) — short-state gating decisions (escalate-or-continue, retry-vs-fail, route selection) call the fusion-mlx decision head instead of burning a full LLM turn; `POST /v1/decisions` ({state, questions}) or `POST /v1/laya/decide` ({prompt, preset}), URL default fusion-mlx :11434 with `FUSION_MLX_DECISION_URL` override
- **Conservative fallback**: `noul` / confidence below threshold / timeout / transport errors fall back to a single LLM turn (model param or `FUSION_MLX_MODEL`); `fallback_llm=false` or missing model fail visibly instead of guessing
- **Self-heal auth**: stale legacy env key 401s trigger one retry with the settings.json backend key (issue #204 two-key model)
- **Short-context constraint**: decision state compacted and hard-truncated to 900 chars (decision head max_len 1024)
- **Savings ledger**: `decision_meta` records engine, route, latency_ms, fallback_reason, usage tokens and `tokens_saved_vs_llm_turn` (laya lane burns zero generation tokens; live P50 ~9ms warm vs multi-second LLM baseline)
- Tests: `tests/test_issue_517_decision_gate.py` (14 cases: both routes, state truncation, all fallback triggers, visible failure modes, fenced-JSON LLM parse, alias/registry, DAG integration)

## v0.5.123 (issue #516 — workflow asset discipline)

- **Versioned workflow assets (#516, PR #518)**: every `POST/PUT /api/workflows` save produces an immutable version (v1, v2, ...) with a canonical sha256 digest via the new `WorkflowAssetStore` (`fusion_cowork/server/workflow_assets.py`); a gate-rejected candidate never becomes the current definition (previous active version stays current), so a modified workflow without a passing gate cannot become active
- **Machine-checkable acceptance gates**: `node_count` / `required_nodes` / `forbidden_nodes` / `required_params` rules evaluated at activation; unknown rule types fail closed; gate failure returns `409 asset_gate_rejected` with per-rule results
- **Regression gate (opt-in `regression.enabled`)**: the candidate definition replays in an isolated thread against recorded golden executions (per-node output digests); mismatch, missing golden cases, replay error or timeout blocks activation
- **Independent audit trail**: per-asset `audit.jsonl` records actor (masked caller key), timestamp, version, digest, prev digest, node-level diff and gate results — queryable via `GET /api/workflows/{id}/audit` without reading execution logs
- **Run↔asset binding**: runs started by `workflow_id` record `workflow_version` + `workflow_digest`; successful runs are recorded as golden regression cases (`RunRegistry.asset_recorder` seam, mirroring `capability_recorder`)
- **Query routes**: `GET /api/workflows/{id}/versions`, `/versions/diff?v1=&v2=`, `/versions/{n}`, `/audit`
- Tests: `tests/test_issue_516_workflow_assets.py` (17 cases: digest stability, all four acceptance rule types + fail-closed, version activation/rejection, audit diff, regression accept/reject/replay-error, golden suite cap, web route flows incl. run version stamping)

## v0.5.122 (issue #508 — approval checkpoint extensions)

- **Structured human reply (#508, PR #514)**: `resolve_hitl(..., reply={...})` stashes the payload on approve; the engine merges it into the gated node input as `human_reply` (same seam as `edited_params` #225 / `batch_verdict` #309) and `approval_gate` passes it through to its output data so downstream nodes read the human's answer; web confirm route accepts `reply` on both the once-approve and confirm paths (TypeError fallback chains kept)
- **Per-node timeout policy**: `approval_gate.timeout_policy.timeout_s` overrides the engine-global `FUSION_COWORK_HITL_TIMEOUT` deadline; `on_timeout: "deny"` synthesizes a deny decision routed through the common deny path (revision loop registers, journal settled + consumed), default stays fail-fast terminal; the W8 pause event — borrowed and cleared by the HITL wait — is restored on the deny path, otherwise the revision loop hangs at the W8 checkpoint
- **Awaiting branch state**: `engine.hitl_waiting_node(run_id)` exposes which node waits on a human decision; run detail exposes `awaiting_human`/`awaiting_node`
- Tests: `tests/test_issue_508_approval_checkpoint.py` (10: reply flow into gate input/output/downstream, reply ignored on deny, timeout override, timeout-deny revision re-ask, malformed policy fallback, awaiting state + run detail + web reply wiring, gate unit passthrough + schema)

## v0.5.121 (issue #509 — NL generator strips hallucinated file paths)

- **Deterministic path sanitize (#509, PR #512)**: the NL delegation generator could invent local paths the user never gave (e.g. `~/Documents/支出记录`), so the first run always failed on a nonexistent path. Post-parse sanitize now blanks any path-like param value (`~/`, `/`, `./`, `../` prefixed; `scheme://` URLs excepted) that does not appear in the user prompt or context, records it in `workflow_def["warnings"]`, and logs the removal; user/context-provided paths pass through untouched. `SYSTEM_PROMPT` forbids inventing paths (sanitize does not rely on prompt compliance)
- **Preview surface**: `chat-delegate` plan carries `warnings`; DelegatePage renders an amber warning banner so blanked paths are visible and fillable before approval
- Tests: `tests/test_issue_509_nl_path_hallucination.py` (10: blank+warning, user/context path kept, URL untouched, dot-relative checked, non-path params untouched, generator e2e via mocked mlx client, prompt rule)

## v0.5.120 (issue #507 — journal HITL decisions consumed on use)

- **Regression fix (#507, PR #510)**: nightly-20261117 flagged cowork gate/revision tasks looping to `error_max_turns` (c12/c22/c23; degraded streak since 11-14). Root cause: the #463 durable replay (`ApprovalJournal.decision_for`, keyed `run_id`+`node_id`) re-applied the first deny when the #328 revision loop re-evaluated the same gate node — second ask auto-denied without waiting, run failed, fresh pending row dangled. Regression window matches #463 (v0.5.111, after the 11-13 floor runs)
- **Fix**: journal decisions are consumed on use — new `ApprovalJournal.consume_run_node(run_id, node_id)` flips decided rows to `status='consumed'` (kept for audit, excluded from `decision_for`); `_hitl_await` consumes in all three adoption paths (durable replay, normal `resolve_hitl` decision, timeout auto-deny). Crash-restart replay contract kept: undecided-but-recorded decisions still replay exactly once
- Tests: `tests/test_issue_507_journal_replay_revision.py` (4: revision loop survives a wired journal, normal/timeout decisions consumed, restart replay applies once then spent); `tests/test_issue_463_durable_hitl.py` updated to the consumed-on-use contract

## v0.5.119 (issue #496 — space chat on kernel TeamMessage plane)

- **Message plane re-point (#496, PR #505)**: `space/kernel_plane.py` (new) — per-space in-process kernel `TeamRuntime` built from the space roster (members + agents); choice documented: the studio daemon `teams.*` surface is a task-board dispatcher with no chat send/inbox plane, so in-process runtime matches the topology. Kernel provides member-validated send, @mention validation, disk-write-confirmed delivery, `reply_to` threading, per-member inbox files verbatim; cowork maps roster ids to kernel member names (deterministic hash) and carries SpaceMessage metadata in the record `transcript` envelope
- **Write path retirement**: `send_message`/`stream_message`/`_agent_respond`/`relay_agents` all write through the plane (mention routes to target member inbox, broadcast fan-out shares one msg_id, ref-only attachments — non-strings dropped+logged); `list_messages` dual-reads kernel plane + legacy chat-table rows (roadmap §7.3 transition); `/api/sessions` space summary `last_message` reads the plane with chat-table fallback; single-member space delivers to self (kernel permits sender==recipient)
- **Web surface**: vendored `@fusion/chat` (fusion-web-shell#157, byte-identical) + `web/src/spaceChatAdapter.ts` (ChatAdapter over the space REST surface, 3s poll subscribe) + SpacePage messages tab renders `ChatView` (mentions/replies capability-gated); `sendSpaceMessage` passes `parent_msg_id`; `GET /spaces/{id}/agents` getter added
- Tests: `tests/test_issue_496_space_kernel_plane.py` (9: mention→kernel inbox not store, unknown mention fails, broadcast single msg_id, reply threading, ref-only attachments + artifact read, legacy dual-read, rebuild persistence, roster APIs intact) + `web/tests/spaceChatAdapter.test.ts` (3) + model-selector stub roster update

## v0.5.118 (issue #497 — journal pending rows hygiene)

- **Approvals inbox hygiene (#497, PR #503)**: `/api/permissions/pending` journal merge no longer surfaces unresolvable `approval_journal` rows — empty `run_id` (recorded before the run binding, can never be woken/resolved) and rows whose run reached a terminal state are skipped; active-run and unknown-run (pre-#399 history) rows stay visible (conservative). Root cause: nightly eval verify filters pendings by node_id/tool_name across ALL runs — one stale row from an old nightly failed every later verification. Dropped-row count logged INFO (issue #497)
- Tests: `tests/test_issue_497_journal_hygiene.py` (4 cases: empty-run_id dropped, terminal-run dropped, active-run kept with source=journal, unknown-run kept)

## v0.5.117 (issue #494 — node substrate + orchestrator kernel convergence, parts A/B/C)

- **Part A node substrate (PR #500)**: `engine/node.py` BaseNode subclasses kernel `fusion_harness.dag_node.BaseNode` (id generation + `node_type` stamping shared); `NodeRegistry` routes registration through a kernel `NodeRegistry` instance — dup-reject (`existing is not node_class`) is kernel code, cowork mirror dict kept for alias/unregister/clear (rebuild + stale-rebuild retry on external `_registry` mutation); coercion stays local lenient per-field (kernel `coerce_params` strict all-or-nothing breaks LLM-generated params — parity gap filed upstream fusion-harness#39); `checkpoint_binding.NodeStateBinder` divergence documented (session keying `run:node` vs run_id); recovery replay test: mid-run crash on 3-node chain, same `execution_id` re-dispatch replays committed receipt without re-execution
- **Part B orchestrator boundary (PR #501)**: `BusinessRole.to_team_member` + `RoleRegistry.to_team_definition` export the business-role catalog as kernel `TeamMember`/`TeamDefinition`; `row_to_team_message` exports mailbox rows as kernel `TeamMessage`; mailbox storage stays the cross-repo SQLite protocol with agent-studio (kernel MSG_TYPES closed set + member-only senders documented as divergence); runner_pool workflow-dispatch divergence documented; persisted-state compat tests (mailbox/roster state reloadable by fresh instances)
- **Part C :11442 audit (PR #501)**: all 8 hardcoded agent-studio endpoints annotated `# product-level call (roadmap §6)` — every site drives agent-studio-side entities (graph/agent runs, team members, approvals store, capability catalog); grep exit criterion met
- Tests: `tests/test_issue_494_part_a_node_substrate.py` (9) + `tests/test_issue_494_part_b_team_convergence.py` (8)

## v0.5.116 (issue #493 — kernel scoped-permissions migration boundary)

- **Scope-matching delegation (#493, PR #498)**: `Permission.matches` file:/command:/url: prefix matching now delegates to `fusion_harness.scoped_permissions._scope_match` (kernel path-boundary fix adopted: `file:/data` no longer matches `/database`; same fix applied to cowork path keys `path`/`output_path`/`save_path`/`source_path` with expanduser on both scope and value); wildcard/subject/empty-params semantics preserved exactly (regression net unchanged)
- **Deliberate non-migrations documented**: `engine.check()` stays cowork-authoritative (kernel ScopedPermissionEngine folds BYPASS/allow-rule/default-allow into one "allow" — tri-state lost, breaks CR-16 ordering); pending-approval queue stays local (kernel PendingApproval lacks card context; kernel resolve() auto-appends allow rules — conflicts #340 confirm-does-not-persist); hook/HITL/trusted/capability/guard = consumer wiring per kernel contract
- **Shim**: `engine/permission.py` re-exports kernel `ScopedPermissionEngine`/`ScopedPermission`/`PendingApproval`/`ScopedPermissionError` + DECISIONS as `KERNEL_DECISIONS`
- Tests: `tests/test_issue_493_kernel_permissions.py` (16 cases: scope-matching parity, on-disk permissions.json compat, consumer-wiring invariants, shim re-exports)

## v0.5.115 (issue #489 — pipeline stage rewind + deployment executor)

- **Rewind API (#489, PR #492)**: `POST /api/runs/{run_id}/rewind` `{node_id, rule?, actor?}` — gate rejection semantics: re-executes from the rewind point onward, steps consumed before it are snapshotted into the resumed run (paid model work never re-executed, resume_from chain mechanics with ancestor summary + token budget); idempotent per run (same `(run_id, node_id)` key returns the same active resumed run); every rewind recorded on the original run (`rewinds: at/node_id/rule/actor/new_run_id`) and mirrored into the resumed run labels (`rewind_of`/`rewind_rule`/`rewind_actor`); gate→node mapping stays caller-encoded
- **deploy_service node (ops, #489)**: deployment executor with healthcheck and app endpoint — `target=docker` (pull → replace container → run -d with env/ports), `target=launchd` (plist validation → launchctl bootstrap, load fallback), `target=script` (install script); stage chain `pull → start → healthcheck` with per-stage status/attempts/duration/log excerpt + stage retries; healthcheck polls until HTTP 200 within deadline; endpoint returned only when healthy (no fake preview); output `{deployed, endpoint, stages, summary}` consumable by a site deployment GUI via run steps
- **Registration**: HIGH_RISK_NODES (local command execution + service lifecycle), aliases 应用部署/部署服务
- Tests: `tests/test_issue_489_rewind_deploy.py` (13 cases, zero network / zero subprocess in CI)

## v0.5.114 (issue #488 — team_call DAG node)

- **team_call node (#488, PR #490)**: drive agent-studio team members from cowork workflows — `nodes/ecosystem/team_node.py::TeamCallNode` calls the `teams.*` dispatcher over JSON-RPC 2.0 (`POST /v1/rpc`, `x-api-key` auth, same seam/env as `studio_run`); `mode=run` (default) = `teams.add_task` → `teams.run_member` → poll `teams.status` to task terminal (output: task_id / status / summary / artifact_ref); `mode=add_task` = board write only (one-way DAG → board mirror with `blocked_by` + `artifact_refs` per design doc §5.4); `mode=run_member` = run an existing task_id
- **Lifecycle guard**: inactive team state (paused/disbanded) rejects before any board mutation and again mid-run (task preserved, never mutated by the DAG side); RPC failure leaves the board untouched; timeout detaches with task_id kept on the board (studio_run detach semantics); T3 missing (JSON-RPC -32601) fails loud with a dispatcher hint — no silent degradation
- **Registration**: HIGH_RISK_NODES (remote multi-step agent execution), aliases 团队调用/团队任务
- Tests: `tests/test_issue_488_team_call.py` (17 cases, JSON-RPC MockTransport stub)

## v0.5.113 (issue #485 — templates as workflow definitions: seed, install, per-run params)

- **Template seeding (#485, PR #486)**: `_seed_template_workflows` registers every builtin (+ custom-dir) template with a workflow graph into the web `WorkflowDefStore` at `create_web_app` startup — fresh deploys can kick off runs by workflow_id immediately (fusion-site factory kickoff no longer 404s `workflow_not_found`). Idempotent via a digest over the raw template workflow (assembled dicts embed timestamps and never converge); refreshes only its own `template_seed` records when the template changes; never clobbers operator-created or install-source definitions
- **Site contract alias**: `product_lifecycle` template declares `web_aliases: ["product_lifecycle_agents"]` — the id fusion-site factory kicks off is registered as an alias record alongside the primary
- **`POST /api/templates/{id}/install` (#485)**: on-demand registration of any template as a workflow definition (custom templates published after startup, explicit installs) with param assembly, alias ids installed alongside, 400 `params_missing` on unresolved template params
- **Per-run params on `/api/runs` (#485)**: template-backed records (`template_id` present) accept `params` — the source template is re-assembled with caller `param_values` before the run starts; `params` on non-template records → 400
- **Fix**: restore the `hitl_notifier` guard a merge artifact swallowed into a comment line in `create_web_app` (injected notifiers are no longer overridden)
- Tests: `tests/test_issue_485_template_seed.py` (13 cases)

## v0.5.112 (issue #480 — mandatory verify_objective node)

- **verify_objective node (#480, PR #483)**: `nodes/ops/verify_node.py` — explicit deliverable-vs-top-level-objective verification as a DAG node (MAST FC3: explicit verification beats implied role prompts); `strategy=keyword` (deterministic case-insensitive rubric containment, zero-LLM, CI-safe) or `strategy=llm` (chat judge, JSON per-item verdict, conservative False on parse miss); `min_ratio` gate (default 1.0), `on_fail=fail` (node FAILED) / `flag` (SUCCESS with passed=false for branch routing); loud FAILED on missing rubric/objective/deliverable; Chinese aliases 目标校验/交付验证
- **Workflow validation policy (#480)**: `Workflow(verification_policy=...)` — `strict` = validate() errors when terminal deliverable chains lack a verify_objective predecessor; `lenient` (default) = warning only; `off` = silent; serialized via to_dict/from_dict
- **ApprovalJournal feed (#480)**: verify_objective outcomes recorded as decided journal rows (action_id `verify:{exec_id}:{node_id}`, params carry objective + rubric, approved = verdict) for audit
- Tests: `tests/test_issue_480_verify_objective.py` (20 cases: node strategies/thresholds/on_fail, validation policy matrix, journal feed)

## v0.5.111 (issues #470/#478/#479 — kernel checkpoint binding, workflow ladder, pipeline fixes)

- **Kernel checkpoint binding (#470, PR #481)**: `engine/kernel_checkpoint.py::KernelCheckpointBinder` wraps harness `CheckpointStore` (pre-execution state per DAG node, `session_id = run_id`, metadata carries node_id/node_name/params) + `ReceiptCache` (committed-node receipts keyed `{run_id}:{node_id}`); `WorkflowEngine(kernel_checkpoints=...)` opt-in seam — same-execution_id re-dispatch replays committed nodes as SKIPPED steps instead of re-executing effects (idempotent zombie resume); default None = zero behavior change
- **Workflow ladder node (#470, PR #481)**: `workflow_ladder` ecosystem node — staged worker ladders on harness `ParallelTeam` (stage-by-stage sequential, workers parallel), stage summaries feed the next stage (`propagate_context`), failure propagation, `allow_partial`, per-stage timeout, loud harness-missing error; HIGH_RISK_NODES + aliases 阶梯编排/工作流阶梯
- **String require_review gate fix (#479, PR #481)**: approval_gate auto-pass coerces `require_review` through the registry bool coercion — template param substitution renders booleans as the string `"false"`, which strict `is False` missed, so headless synthetic runs paused at every gate
- **Pipeline interpolation fixes (#478, PR #481)**: `${step.*}`/`${result.*}` refs accept an optional `|literal` fallback (missed paths degrade instead of leaving unresolved refs); product_lifecycle n3/n9 artifact-id handoff falls back to inline report when seats produce no artifacts; n12 `issue_number` references `${step.n6.result.number}` explicitly (ambient `${result.number}` resolved against the nearest upstream envelope and broke)

## v0.5.110 (issues #466/#470-scope follow-ups — CI gate, docs, export hardening)

- **Orchestration benchmark gates CI (#466 final piece, PR #475)**: new `benchmark-orchestration` job runs `fusion-cowork benchmark orchestration` on every code PR — the 6 deterministic scenarios must score 100 or the run fails (evolution plan W8 acceptance: benchmark runs in CI alongside the test matrix)
- **Admin audit export hardened (PR #476)**: `/api/admin/audit/export` now emits records in strict chronological order (audit rows + run.finished sorted by `time_unix_nano`) and the run-view assertion no longer depends on record position — export order is stable regardless of store write timing
- **Test fixture isolation (PR #474)**: the admin-takeover test client injects a tmp_path-isolated `space_data_dir` so assertions no longer read ambient audit rows from the shared default SpaceStore on machines running a live web serve
- **Evolution plan doc landed (PR #458)**: `docs/evolution-plan-2026-11.md` merged into the repo (docs-contract frontmatter included)

## v0.5.109 (issues #459/#460/#461/#462/#463/#464/#465/#466/#467 — evolution plan 2026-11 batch)

- **Inbound triggers (#459, PR #468)**: token-authed webhooks start runs — trigger CRUD (`GET/POST /api/triggers`, `DELETE /api/triggers/{id}`, token masked at rest) + `POST /api/hooks/trigger/{token}` (202, `compare_digest` token check, `/api/hooks/` prefix exempt from static key) resolves the bound workflow and launches a run with trigger params overlaid by the JSON payload; `wait_for_event` node parks the run mid-workflow until a matching external event resumes it (timeout = visible failure)
- **Session checkpoint (#460)**: step snapshots carry `session_id` — resume adopts the original `SessionStore` session instead of creating a new one, and the adopted session id is injected into downstream node inputs as `_session_id` (agent seat nodes continue their multi-turn history across resume); old snapshots without `session_id` behave byte-identical
- **Cross-run concurrency gate + spend attribution (#461, PR #469)**: `engine/run_gate.py` — named `concurrency_key` gates serialize resource-bound nodes across runs while distinct keys interleave (fair share); per-run wave concurrency; token/spend rollup per step and per run surfaced in run records
- **`sub_workflow` node (#462)**: nested DAG execution (`nodes/ecosystem/subworkflow_node.py`) with an isolated sub-execution and result propagation; cycle protection via depth budget
- **Durable HITL (#463)**: `engine/approval_journal.py` on sqlite — pending approvals survive serve restarts; HITL decisions from web and webhook now enter the tamper-evident audit hash chain (`hitl.resolve` audit entries, fire-and-forget with strong-ref task set + WARN on failure); timeout denials stay in the journal with `decided_by=timeout`; `SpaceStore.initialize()` double-run race guarded (asyncio.Lock + `_initialized` sentinel)
- **OTel trace spine (#464)**: `observability/trace.py` — `trace_id` = execution id, W3C `traceparent` parse/propagation, per-wave spans on the engine; upstream passthrough to fusion-mlx tracked as fusion-gateway#654 (out of repo per issues-only rule)
- **Wave-boundary mutation (#465)**: `remove_node` / `retarget_edge` run directives validated against the pending wave — structured 400 (unknown node/edge) and 409 (node not in pending wave) instead of silent drops
- **Orchestration benchmark (#466)**: `fusion-cowork benchmark orchestration` — 6 deterministic scenarios (linear chain, diamond fanout, retry-on-failure, wave parallel, sub-workflow nesting, type coercion) over registered probe nodes; score gate (100 required, CLI exit 1 otherwise) ready as a CI check
- **Coordinator fan-out + session fork (#467)**: `coordinator_fanout` runs workers as isolated fusion-harness `SubagentRunner` subagents (own session ids, narrowed tool allowlists, capped budget/turns, summary-only return; harness missing = loud FAILED pointing at `pip install 'fusion-cowork[harness]'`); `session_fork` branches the parent session into parallel child branches (`{parent}:fork:{name}`) with gather at the merge node — both HIGH_RISK gated, Chinese aliases registered (`协调分发`/`子代理分发`, `会话分叉`/`会话分叉并行`)
- Tests: `tests/test_issue_459_triggers_wait_event.py` … `tests/test_issue_467_fanout_session_fork.py` (issue-named files, one per workstream) + audit-chain wiring cases in `tests/test_issue_463_durable_hitl.py`

## v0.5.108 (issue #453)

- **HITL early-approval race fixed (`_hitl_await`)** — an approval arriving while the engine was still in its pre-wait awaits (hitl_pending NOTIFICATION hook, HITL email) had its wake signal wiped by the pause-event clear before the wait loop: the approved node was either auto-denied at HITL timeout or the run hung forever at the between-node W8 checkpoint with the node already executed (live signature: approved shell_exec stays blocked, run never finalizes). Decision/cancel check now runs at the top of every wait iteration and the event is cleared only when no decision exists (check + clear are await-free, atomic under the event loop); break-with-decision keeps the event set so the W8 checkpoint passes and the run finalizes normally. Regression test simulates the approval racing the hook fire (`tests/test_issue_453_tool_hitl_resume.py`).

## v0.5.107 (issue #452)

- **Demo contract gate (`demo_contract` node)** — AGENTS.md rule 7 "delivery is experience-able" wired into the delivery pipeline:
  - Three-piece validation (semantics mirrored from the meta-repo `check-demo-runnable.py`): `docker-compose.demo.yml` with per-service healthchecks, `demo.yaml` (web.port/terminal entry, optional mobile section: platform android|ios + artifact + stream), non-empty stub pack (`demo-stubs/` or `tests/fixtures/stubs/`). Missing pieces fail the delivery with an actionable error listing every violation
  - Bundle manifest output: slug, compose services, entry points, mobile section, stub dir + recorded fixture list — the payload the executor demo API consumes; optional meta-gate subprocess run (only violations naming this repo block; other repos warn), secret scan on stub pack (on by default) fails on credential-looking content — zero real customer data in the bundle
  - Opt-in executor registration (`register=true`): POST `{slug, kind, bundle}` to `<executor_url>/api/v1/demo/register` (`FUSION_EXECUTOR_URL`); unconfigured executor or non-2xx fails loudly. Executor-side e2e tracked with fusion-executor#68
  - `product_lifecycle` gains `n13 demo_contract` after close-out; `demo_gate` defaults false = success no-op (existing and synthetic-E2E runs byte-identical); empty `demo_deliverable_dir` resolves via `FUSION_BUSINESS_ROOT/<slug>`
- Tests: `tests/test_issue_452_demo_contract.py` (23 cases) + #307 template pin 14 → 15 nodes
- #451 (anonymous `/shell/` raw JSON) verified fixed live — gateway-side (`shellLoginRedirect`), closed with evidence, no cowork change

## v0.5.106 (issue #448)

- **Shell registry loop observability**: the registration loop logged bare exceptions with no target and spammed a WARNING every cycle during a gateway outage, and `/health` carried no registration signal — operators could not tell a config error (wrong host/port) from a gateway outage, and the failure rate was invisible. Fixes:
  - Loop startup logs the resolved gateway URL (`gateway=... module=... interval=...s`; admin key never logged)
  - Exceptions classified — `httpx.ConnectError` names the target (`connection refused/unreachable: <gateway>`), other httpx errors prefixed, unknown errors passed through
  - Invalid `FUSION_SHELL_GATEWAY_URL` fails fast at startup (ERROR log + no network loop) instead of looping forever
  - Sustained failure rate-limited: first 9 cycles keep per-cycle WARNINGs; from the 10th consecutive failure one ERROR summary per hour (`consecutive_failures` + target URL), suppressed cycles stay silent; recovery resets the counter
  - `/health` now carries `shell_registration` (`enabled` / `registered` / `gateway` / `last_error`) so supervisor/alerting can flag `registered=false`
- Tests: `tests/test_issue_448_registry_observability.py` (11 cases: URL validation, fail-fast, error classification, health transitions, hourly ERROR rate limit, recovery reset, /health envelope)

## v0.5.105 (issues #442/#443/#444/#445)

- **Gate approval semantics (#442)**: approving an `approval_gate` HITL card without `once:true` woke the run but the post-wake permission recheck denied it — #340 deliberately does not persist gate approvals as rules, so the recheck always refused. Gate tools (`HITL_GATE_TOOLS`) now skip the recheck on explicit approval; non-gate nodes keep the recheck path unchanged
- **Resume at a gate re-arms the HITL wait (#445)**: pause/resume shares the pause event with the HITL wait — resuming a run parked at a gate woke the wait with no recorded decision, treated as a denial (step 0.000s, run failed) before any approval could land. The wait now re-arms when woken without a decision or cancel, preserving the remaining #187 deadline; a later confirm wakes the run normally
- **Base-verdict leak fix (#444)**: base-verdict step output no longer carries the raw `matched` object (other customer's slug/repo leaked verbatim through `GET /api/runs/{id}`); `matched` is now `{}` for base, same policy as `matched_visible`. Template interpolation unaffected
- **Seat requirement wiring (#443)**: `product_lifecycle` n1 BA seat input embeds `${param.task_title}` + `${param.task_prompt}` — the seat previously received only the slug and hallucinated an unrelated PRD; n3/n9 already carry PRD/arch content (#346)
- Tests: `tests/test_issue_442_445_hitl_batch.py` (9 cases) + #422 base assertion updated

## v0.5.104 (issue #439)

- **CJK matching fix in `historical_match`**: contiguous CJK runs tokenized as a single token, so Chinese requirements never matched Chinese capability lists (score always 0.0, verdict always `new`). CJK runs now segment into character bigrams (single chars kept as-is) before scoring; latin/digit tokenization and the deterministic zero-LLM containment contract unchanged; stopword filtering stays symmetric on both sides
- Tests: `tests/test_issue_439_cjk_match.py` (17 cases: bigram segmentation, single-char runs, mixed EN/CN, partial/zero overlap, extend/new verdicts, English regression)

## v0.5.103 (issue #427)

- **Extension-run traceability (remaining in-repo scope of #427)**:
  - `historical_match` emits `extension_label` (`extension` when verdict=extend, empty otherwise) and `extension_contract` (deliverables for extend runs: PR label `extension`, a CHANGELOG top-level `## Extension Log` entry listing the capabilities added, PR body stating it extends the existing product); new/base verdicts emit empty strings so labels and the coder prompt stay byte-identical
  - `github_api` drops blank labels — the verdict-keyed extension label placeholder collapses cleanly on non-extension runs
  - `product_lifecycle`: n6 task issue carries the extension label placeholder, n7 coder prompt appends `extension_contract`
  - base-verdict extraction path deliberately out of cowork (cross-repo writes forbidden; needs the companion process on the multi-nodes side) — tracked on the issue
  - Tests: `tests/test_issue_427_traceability.py` (6 cases) + #307 label pin
  - Shipped earlier for #427: verdict card + re-verdict toggle (v0.5.101, PR #430)

## v0.5.102 (issue #431)

- **desigma-mcp integration — customer design docs flow into the delivery pipeline**:
  - `mcp_stdio` helper: newline-delimited JSON-RPC over a subprocess (initialize → notifications/initialized → tools/call sequence, per-request timeout, server always terminated incl. protocol errors). Spawn gated by `FUSION_COWORK_MCP_STDIO_ALLOW` — exact basename allowlist, empty/unset = deny all (fail-closed)
  - `mcp_client` node: new `transport=stdio` mode (`command`/`args` params); Streamable HTTP path untouched; JSON-string arguments still parsed (#211 semantics)
  - New `design_context` node: empty `workspace` → success no-op with empty `design_section` (zero-design runs byte-identical to prior behavior); with a workspace exports the doc structure (`desigma_get_document`) + node list (`desigma_list_nodes`) + per-language codegen (`desigma_generate_code`, frame auto-picked from the list when `frame_id=0`) into a full `design_section` block carrying the implement-from-design red line (deviations only where fd-design-lint flags)
  - `product_lifecycle`: `n4d` `design_context` step after gate A; n7 coder prompt appends `design_section` (empty string = prompt unchanged byte-for-byte); new params `design_workspace` / `design_command` / `design_frame_id` / `design_languages` / `design_timeout`, all defaulting to no-design behavior
  - `design_context` deliberately not in HIGH_RISK_NODES: the no-op path never spawns and the empty-default allowlist already refuses every command — high-risk classification would HITL-pause zero-design runs and break the unchanged-behavior red line
  - Tests: `tests/test_issue_431_desigma.py` (21 cases: allowlist, stdio protocol, node paths, template wiring, no-design regression) + #307 pin 13 → 14 nodes

## v0.5.101 (issue #422 F-1)

- **Match verdict card in run view + re-verdict (F-1 of the #422 conditional-pass acceptance)**:
  - `product_lifecycle` template: `n4m` `historical_match` moved before gate B (arch review) — edges now `n3 -> n4m -> n4 -> n5`; the pause at the confirm gate shows the completed verdict, matching the approved prototype intake flow (match auto-completes before the single human point)
  - Engine: new run directive action `override_output` — merges a dict into an already-executed node's output data so downstream `${step.<id>.<path>}` interpolation picks up the flipped verdict; unexecuted targets refused (fail-closed, `set_params` covers that case); a user-correction marker step lands on the timeline; web API `DIRECTIVE_ACTIONS` whitelists the action
  - Run view (`#/runs/<id>`): `historical_match` steps render as a dedicated verdict card — verdict badge (extend / base / new), match % vs threshold, capability gaps, candidate count; detail expand shows the matched project (extend) or the privacy note (base — name hidden per red line); "try existing project" opens the matched repo (extend only); "re-verdict: new project" submits `override_output` (extend/base only — `new` cannot claim a repo, `base->extend` would cross the customer red line); card display applies override payloads from `record.directives` so the flip shows immediately
  - Tests: 3 engine cases (override flows downstream + marker, unexecuted target refused, merge dict required), template wiring/#307 pin updated, 6 bun cases (`matchVerdictView` extraction, privacy fields, override application)

## v0.5.100 (issue #422)

- **Historical-project match before scaffolding (product_lifecycle)** — part 1 of #422, follow-ups in #427:
  - New `historical_match` node (ops): deterministic capability-overlap scoring (containment, zero LLM cost, replay-safe) over candidate projects (inline `candidates` or `candidates_file` JSON); three-way verdict — `extend` (same-customer candidate, downstream clones the existing repo) / `base` (other customer's candidate, matched details hidden — no cross-customer repo access or name disclosure) / `new` (fresh scaffold, prior behavior); `gaps` = required minus matched capabilities
  - Engine `skip_if` primitive: `NodeConfig.skip_if` conditions (`{source, path, equals|not_equals|in|not_in}`, all must match) evaluated after input interpolation and before the permission check — skipped nodes record `NodeStatus.SKIPPED` with the matched condition and never enter the HITL gate; missing source node fails closed
  - `repo_scaffold` extend mode: `verdict=extend` + `extend_repo` clones the matched repo (`--depth 50`) instead of scaffolding; GitHub token injected via `GIT_CONFIG_*` env only (never argv); existing non-empty worktree reused
  - `product_lifecycle` template: new `n4m` `historical_match` step between gate B (arch review) and scaffold; `verdict`/`matched_repo` wired into n5; new params `match_candidates` / `match_candidates_file` / `match_threshold` (0.6) / `own_customer` / `required_capabilities` — all default to prior always-scaffold-new behavior
  - Tests: `tests/test_issue_422_match.py` + `tests/test_issue_422_skip_if.py` (22 cases) + `test_issue_307` template pin updated to 13 nodes

## v0.5.99 (issue #387)

- **Synthetic E2E mode for the product_lifecycle pipeline** — zero real-model tokens, zero GitHub writes, unblocked by replay-dev going live (fusion-mlx#1518, deterministic zero-cost replay provider):
  - `github_api` gains `dry_run`: deterministic canned results per op family (`issue_create` / `linked_pr` / `pr_get`), still enforcing op validity + repo whitelist, no `GITHUB_TOKEN` required
  - `claude_dispatch` gains `dry_run`: no claude session spawn, deterministic pseudo-PR output, whitelist/issue_number/prompt/cwd checks still enforced
  - `studio_run` gains `model`: seat model pinning via `/v1/runs` body `spec.model` (synthetic mode pins `replay-dev`)
  - `product_lifecycle` template gains three synthetic switches, all default off (production behavior unchanged): `seat_model` -> n1/n3/n9 `model`; `gates_human` -> gate A/C `require_review` (gate B stays on the independent `review_arch` switch, #413); `node_dry_run` -> `dry_run` on n6/n7/n8/n11/n12
  - New nightly synthetic E2E workflow (`.github/workflows/nightly-synthetic.yml`) on the self-hosted mac runner (`synthetic` label): preflight the four local services, seed allow-rules for `studio_run`/`claude_dispatch`, launch the synthetic run through the expert channel, poll to terminal, assert every step succeeded; scheduled nightly + `workflow_dispatch`
  - Tests: `tests/test_issue_387_synthetic.py` (17 cases)

## v0.5.98 (issues #413/#416/#418/#409)

- feat: intake gains the architecture-review choice — `launch-intake` accepts `review_arch` (default false, 不评审 = auto-pass); `approval_gate` gains `require_review` and when false the engine skips the permission/HITL check and the node output records `auto_passed`/`review_arch`; TemplatesPage intake form gains the no-review / review-required radio; gates A and C untouched (#419).
- fix: repo_scaffold no longer doubles the `ai-` prefix on intake slugs (dir/package/title use the normalized slug) (#419).
- feat: intake repo owner defaults to the `dahai80-business` org (owner decision 2026-11-09), overridable via `FUSION_BUSINESS_GITHUB_OWNER` (#419).
- fix: studio_run default upstream wait 900s -> 1800s with a template-level `studio_wait_timeout` (default 1800) wired into all three seats; github_api issue_create dedupe search q truncated to the 256-char API limit, long task titles no longer 422 (#419).

## v0.5.97 (issues #404/#410/#414)

- feat: HITL email notification at every human touchpoint — every approval gate / agent-node permission pause emails the responsible user at their fusion-identity registered address (no new email storage; recipient resolved from the run's identity token via read-only `IdentityClient.get_user_email`, `FUSION_COWORK_NOTIFY_EMAIL` override). SMTP env-injected only (`SMTP_HOST/PORT/USER/PASS/FROM/TLS` — absent = disabled), fire-and-forget daemon thread with 3 attempts, failure logs a WARN and never blocks the pipeline; plain-text English body with run_id, node, `#/pipeline/<run_id>` deep link; resolved acks opt-in via `SMTP_NOTIFY_RESOLVED=1`. Live-verified end-to-end against a local SMTP sink (pending + resolved mails, correct body/deep link) (#411).
- fix: resume-from 500 on template-sourced runs — `RunRegistry.resume_from` assumed `workflow_def.nodes` is a list; template runs persist nodes as a dict, so every resume of an intake/template run raised `AttributeError`. Both shapes accepted (#411).
- fix: intake launch doubled the `ai-` slug prefix on template scaffold paths (`business/ai-ai-<name>`) — the template's `slug` param is the bare product slug; launch-intake now strips the prefix for the template param only, registry/repo/labels keep the prefixed form (#415).

## v0.5.96 (issue #400)

- feat: delivery-pipeline intake mode — the customer provides exactly one thing, a requirement text; everything else is derived server-side. New `fusion_cowork/server/intake.py`: deterministic slug derivation (ASCII words from the first line, CJK falls back to a content sha1), collision-safe `-2` suffix against `business/registry.yaml`, idempotent private-repo ensure via the GitHub API (existing repo = reuse), textual registry insertion that preserves comments (`source: pipeline` + run_id backfill), and a check-slugs gate that must exit 0 before any repo creation. `POST /api/templates/{id}/launch-intake` (dry_run preview 200 / launch 202, `source=intake` runs) + TemplatesPage intake panel with the explicit-params form moved under Advanced. Token discipline: `GITHUB_TOKEN` env only, never request body, never logged (#405).

## v0.5.95 (issue #399)

- fix: `RunRegistry.list()` falls back to persisted terminal summaries — after a service restart `/api/runs` returned an empty list while run history was on disk; the list now merges the latest 100 persisted summaries with live runs (memory wins, newest-first, `space_id` filter honored). run_summaries schema v4 adds `space_id` (v3 databases migrate via idempotent ALTER). Verified live on :11461 — the restart that previously blanked the run-history GUI now returns the pre-restart runs (#401).

## v0.5.94 (issues #386/#388/#389/#391/#395)

- feat: n8n workflow importer v1, import-only with a runnability guarantee — per-node coverage report (mappable / mappable_with_warning / unsupported, never silently dropped), n8n expression subset -> `${step...}` translation (shared contract fixtures, IF/Set operands included, contains direction fixed), 0903 canvas schema output, import vs imported_verified status honesty, two genuine community exports as real-world fixtures + verify CLI (#397).
- feat: run source/labels persisted + terminal run summaries (#390).
- feat: pipeline node-boundary contract test pack (#392).
- test: fault-injection chaos suite — seven scenarios (kill boundary, rerun scope, upstream 503, cancel long-gen, placeholder mismatch, budget park, deploy drift) (#393).
- test: vendored agent-studio run API contract fixtures consumed by studio_run tests (#396).

Entries are distilled from git tags and merge-commit subjects; full per-issue notes live in the referenced issues and the git history. Format: Keep a Changelog, versions are git tags.

## v0.5.93 (issue #382)

- feat: transactional outbox — fusion-harness kernel (harness#11) wired into the engine: one-transaction node-result + effects journal, idempotent GitHub write receipts, boot reconcile, opt-in effect worker with persisted backoff (#384).

## v0.5.92 (issue #378)

- fix: node-resolved watchdog floor — `BaseNode.watchdog_floor()` lets param-driven deadlines (claude_dispatch) raise the engine watchdog; engine never kills a node before its own deadline (#379).
- fix: dispatch timeout detach carries explicit `outcome=detached_session_still_running` + pid; cancel log shows both timeouts.

## v0.5.91 (issue #373)

- fix: product_lifecycle seat_max_turns default 24 → 48 (#376).
- fix: studio_run report-only recovery run on "Max iterations" budget exhaustion, on by default; upstream causes filed at fusion-agent-studio#640.

## v0.5.90 (issue #372)

- fix: crash-pause evidence — recovery logs the node executing at crash time (#374).
- fix: honest resume — dead-task resume relaunches from the success-step snapshot instead of fake-running.
- fix: stall watchdog — running run with no events for FUSION_COWORK_RUN_STALL_SECONDS (default 300) is crash-paused with cause.

## v0.5.89 (issue #368)

- fix: all-state issue dedupe — `issue_create` dedupe searches open+closed issues, delivered-and-closed task issues reused on reruns (#369).
- fix: `repo_scaffold` overwrite non-destructive — fills missing scaffold files only, never rewrites existing files.
- fix: no-op delivery contract — dispatch session closing the issue as duplicate/invalid succeeds (`closed_no_pr`); `linked_pr` require-gate passes closed issue without PR.

## v0.5.88 (issue #363)

- fix: explicit seat turn budget — studio_run gains a `max_turns` param (forwarded as `spec.max_turns` on the /v1/runs body); product_lifecycle exposes `seat_max_turns` (default 24) into all three studio_run seats; studio's 8-turn default no longer starves multi-artifact roles (#366).

## v0.5.87 (issues #361/#362)

- fix: template scaffold-overwrite threading — product_lifecycle exposes `scaffold_overwrite` (bool, default false) into n5 repo_scaffold, pipeline reruns no longer hard-fail on an existing work tree (#364).
- fix: linked_pr closing-link contract — `pr_link_strength` (closing|mention) computed from the PR body closing keyword; `require_closing_link` blocks mention-only (hygiene) PRs; claude_dispatch success output carries `session_claim` for HITL review; template `task_prompt` demands `Closes #N` and wires `require_closing_link` (default true) into n8 (#364).

## v0.5.86 (issue #358)

- fix: claude_dispatch timeout detaches the dispatch session instead of hard-killing it mid-delivery; engine node-watchdog cancellation detaches to the same watcher; default timeout 1800s -> 3600s with `FUSION_COWORK_CLAUDE_DISPATCH_TIMEOUT` override (#359).
- docs: adopt fusion docs-system v1.1 contract (platform x service) — six Tier 0/1 docs, frontmatter across in-scope markdown, CI validator workflow (#357).

## Unreleased

## v0.5.85 (issues #351/#352/#353, #356)

- fix: studio_run default timeout 900s + env override + detach instead of cancel (#354).
- fix: pipeline rerun idempotency + claude_dispatch permission mode (#355).

## v0.5.84 (issues #346/#347, #350)

- fix: product_lifecycle passes canonical artifact id into downstream seats.
- fix: claude_dispatch passes through claude auth env vars + crash output hardening.

## v0.5.83 (issue #343, #345)

- fix: result-ref envelope fallback + unresolved interpolation loud fail.

## v0.5.82 (issue #340, #342)

- fix: v0.5.82 patch (see issue #340 for details).

## v0.5.81 (issue #337, #339)

- fix: v0.5.81 patch (see issue #337 for details).

## v0.5.80 (issue #334, #336)

- fix: v0.5.80 patch (see issue #334 for details).

## v0.5.79 (issues #326/#327/#328, #333)

- fix: v0.5.79 patch (see issues #326/#327/#328 for details).

## Earlier

See git tags `v0.5.x` and the issue tracker (github.com/dahai80/fusion-cowork/issues) for the full history.
