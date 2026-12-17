---
doc_id: fusion-cowork/cowork-dispatch-827-plan
product: fusion-cowork
class: platform
entry: developer
doc_type: guide
title: Issue #827 office_research_deck style generic dispatch implementation plan
audience: maintainers
status: stable
version: 0.5.185
updated: 2026-12-17
owner: @dahai80
source_of_truth:
  - docs/superpowers/plans/2026-12-17-cowork-dispatch-827.md
issue: 827
---

# Cowork Dispatch Generic Workflow Registry Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Console/site dispatch cowork workflows by stable `workflow_id` through `cowork.dispatch` with trace_context passthrough and visible errors.

**Architecture:** The registry is the builtin template list in `TemplateManager` (templates carrying a `workflow` body are dispatchable). The web plane gains `POST /api/dispatch` reusing `RunRegistry.start`; the Desk RPC gains `cowork.workflows.list` / `cowork.dispatch` / `cowork.run.status` backed by its own engine + `RunRegistry`. trace_context rides the run record and `team_call` payloads.

**Tech Stack:** Python 3.12, FastAPI (web plane), DeskRPC JSON-RPC (UDS), pytest offline stubs.

**Spec:** `docs/superpowers/specs/2026-12-17-cowork-dispatch-827-design.md`

## Global Constraints

- English-only comments/logs/errors; 4-space indent; no docstrings; always logging.
- Tests offline: httpx MockTransport / stub engines; registry snapshot/restore around `NodeRegistry` use.
- Test file: `tests/test_issue_827_cowork_dispatch.py` (issue-numbered convention).
- ruff pinned 0.16.3, line-length 120; CLAIM lint ≥2 tags in `engine/workflow.py` untouched.
- Env-gated opt-ins default OFF — no new env flags in this plan; `FUSION_COWORK_WEB_URL` has a default (R4), absent env = default URL.

## Review Focus

- Empty search results → `${step.search.results.0.url}` misses, literal kept (WARN), `fetch_url` then fails on a garbage URL — the run must fail visibly with that node error, never silently produce an empty deliverable. Pinned by `test_multi_step_research_run_empty_search_fails_visible` (Task 1).
- `trace_context` not a dict (string/list) → dispatch returns 400 with explicit error, nothing persisted. Pinned in Task 2.
- `workflow_id` case mismatch (`Office_Research_Deck`) → `unknown_workflow`, exact-match only. Pinned in Task 2.
- `FUSION_COWORK_WEB_URL` with trailing slash → `events_url` must not contain `//`. Pinned in Task 2.
- `cowork.run.status` for an unknown run_id → visible `run_not_found` error, not a crash. Pinned in Task 4.

---

### Task 1: builtin templates `multi_step_research` + `agent_team_dispatch`

**Files:**
- Modify: `fusion_cowork/templates/template_manager.py` (builtin template list, after `office_research_deck` entry)
- Test: `tests/test_issue_827_cowork_dispatch.py`

**Interfaces:**
- Consumes: `TemplateManager.template_to_workflow(template_id, param_values) -> Workflow|None`; engine data passing (default edge merges upstream output keys; port edges `source_output`/`target_input`; `${step.<id>.<path>}` refs with list index support).
- Produces: template ids `multi_step_research` (params: `query` string required-by-convention, `max_results` int default 5) and `agent_team_dispatch` (params: `team`, `member`, `task_title`, `task_desc`, `brief`, `mode` default "run", `trace_context` object) — both assemble to valid `Workflow` objects.

Template definitions (exact):

- `multi_step_research` nodes:
  - `{"id": "search", "name": "web_search", "config": {"params": {"query": "${param.query}", "max_results": "${param.max_results}"}}}`
  - `{"id": "page", "name": "fetch_url", "config": {"params": {"url": "${step.search.results.0.url}"}}}`
  - `{"id": "notes", "name": "file_output", "config": {"params": {"file_name": "research_notes", "format": "markdown"}}}`
  - edges: `{"source_id": "search", "target_id": "page"}` and `{"source_id": "page", "target_id": "notes", "source_output": "content", "target_input": "data"}` (A-1 port routing).
- `agent_team_dispatch` nodes:
  - `{"id": "dispatch", "name": "team_call", "config": {"params": {"team": "${param.team}", "member": "${param.member}", "mode": "${param.mode}", "task_title": "${param.task_title}", "task_desc": "${param.task_desc}", "brief": "${param.brief}", "trace_context": "${param.trace_context}"}}}`
  - edges: `[]` (single node; `team_call` run mode performs the create_task → run_member → poll chain internally).

- [ ] **Step 1: Write failing tests** — in `tests/test_issue_827_cowork_dispatch.py`:
  - `test_builtin_registry_contains_first_batch`: `TemplateManager().list_templates()` ids ⊇ {`office_research_deck`, `multi_step_research`, `agent_team_dispatch`}.
  - `test_multi_step_research_assembles_valid_workflow`: `template_to_workflow("multi_step_research", {"query": "x", "max_results": 5})` → `wf.validate() == []`, 3 nodes, edge `page→notes` carries `source_output="content"`, `target_input="data"`.
  - `test_multi_step_research_run_empty_search_fails_visible`: execute the assembled workflow with a stubbed `web_search` returning `results: []` (monkeypatch `NodeRegistry.create("web_search")` instance execute or patch the class) — the run reaches terminal with status != success and the `fetch_url`/downstream step error is non-empty (visible failure, no silent empty deliverable).
  - `test_agent_team_dispatch_assembles_valid_workflow`: `template_to_workflow("agent_team_dispatch", {...all params...})` → `wf.validate() == []`, 1 node named `team_call`.
- [ ] **Step 2: Run tests, verify RED** — `pytest tests/test_issue_827_cowork_dispatch.py -q`; expected FAIL: templates not found.
- [ ] **Step 3: Add both template dicts** to the builtin list in `template_manager.py`, same dict shape as `office_research_deck` (id/name/description/category/tags/icon/difficulty/estimated_time/needs_ai/web_aliases/params/workflow).
- [ ] **Step 4: Run tests, verify GREEN** — same command; then `pytest tests/test_issue_823_deck_site_dispatch.py -q` still green (seed test counts).
- [ ] **Step 5: Commit** — `feat(templates): add multi_step_research and agent_team_dispatch builtin workflows (#827)`

### Task 2: `trace_context` on runs + `POST /api/dispatch`

**Files:**
- Modify: `fusion_cowork/server/web_api.py` — `RunRegistry.start(...)` gains `trace_context: Optional[Dict[str, Any]] = None` (stored verbatim on the record, default `{}`); new route `POST /api/dispatch`.
- Test: `tests/test_issue_827_cowork_dispatch.py`

**Interfaces:**
- Consumes: `RunRegistry.start` (Task above), `TemplateManager().template_to_workflow`, auth pattern from `POST /api/runs` (`_module_key()` / Bearer key).
- Produces: `POST /api/dispatch {workflow_id, params, trace_context}` → 202 `{run_id, status, events_url, trace_id}`; errors: 404 `{"code": "unknown_workflow", ...}`, 400 `{"code": "params_missing", ...}` (existing template machinery), 400 explicit message when `trace_context` is not a dict. Run detail (`GET /api/runs/{id}`) echoes `trace_context`. `events_url = FUSION_COWORK_WEB_URL.rstrip("/") + /api/runs/{run_id}/events` (env default `http://127.0.0.1:11461`).

- [ ] **Step 1: Write failing tests** (TestClient + stub engine, pattern from `tests/test_issue_823_deck_site_dispatch.py::test_site_dispatch_returns_202...`):
  - `test_dispatch_returns_202_with_events_url`: post `{"workflow_id": "multi_step_research", "params": {"query": "q", "max_results": 5}, "trace_context": {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"}}` → 202; body has `run_id` startswith `run_`, `events_url` == `http://127.0.0.1:11461/api/runs/{run_id}/events`; `GET /api/runs/{run_id}` echoes `trace_context` exactly.
  - `test_dispatch_trailing_slash_web_url`: set `FUSION_COWORK_WEB_URL=http://127.0.0.1:11461/` → `events_url` has no `//` after scheme.
  - `test_dispatch_unknown_workflow_fails_visible`: `workflow_id: "Office_Research_Deck"` → 404, `code == "unknown_workflow"`.
  - `test_dispatch_rejects_non_dict_trace_context`: `trace_context: "wi-1"` → 400, explicit message.
  - `test_dispatch_missing_template_params_rejected`: `params: {}` (template has `${param.query}`) → 400 `code == "params_missing"`.
- [ ] **Step 2: Run, verify RED** — expected 404 route not found.
- [ ] **Step 3: Implement** — add `trace_context` param + record field in `RunRegistry.start`; add `/api/dispatch` route next to `POST /api/runs` reusing the same auth + template assembly block (extract the template resolution/param-substitution block into a local helper if it avoids duplication; otherwise call `template_to_workflow` directly — assemble → `validate()` → `registry.start(workflow_def, workflow_id=..., source="cowork-dispatch", labels={"kind": workflow_id}, trace_id=..., trace_context=...)`).
- [ ] **Step 4: Run, verify GREEN** — both new tests and `pytest tests/test_issue_823_deck_site_dispatch.py tests/test_issue_209_run_labels.py -q` (record-shape neighbors).
- [ ] **Step 5: Commit** — `feat(server): POST /api/dispatch with trace_context passthrough (#827)`

### Task 3: `team_call` forwards `trace_context` to agent-studio

**Files:**
- Modify: `fusion_cowork/nodes/ecosystem/team_node.py` — wherever `teams.add_task` params are built, merge `"trace_context": <node param trace_context>` when present and truthy.
- Test: `tests/test_issue_827_cowork_dispatch.py`

**Interfaces:**
- Consumes: Task 1's `agent_team_dispatch` template param `trace_context` (arrives in `config.params` via `${param.trace_context}`), `_rpc_call(client, method, params)` helper.
- Produces: `teams.add_task` JSON-RPC params carry `trace_context` verbatim when the node was given one; absent → payload has no `trace_context` key (zero change for existing callers).

- [ ] **Step 1: Write failing test** — `test_team_call_add_task_carries_trace_context`: stub the httpx transport (MockTransport, pattern from `tests/test_issue_488_team_call.py`) capturing the `teams.add_task` request; run TeamCallNode with `config.params = {"team": "t", "member": "m", "mode": "add_task", "task_title": "T", "trace_context": {"work_item_id": "wi-1"}}`; assert captured `params["trace_context"] == {"work_item_id": "wi-1"}`. Second call without the param asserts `"trace_context" not in captured params`.
- [ ] **Step 2: Run, verify RED** — expected: captured params lack `trace_context`.
- [ ] **Step 3: Implement** — in the add_task param builder: `trace_context = params.get("trace_context"); if isinstance(trace_context, dict) and trace_context: payload["trace_context"] = trace_context` (non-dict values ignored with a warning log, never crash).
- [ ] **Step 4: Run, verify GREEN** — new test + `pytest tests/test_issue_488_team_call.py -q`.
- [ ] **Step 5: Commit** — `feat(team): forward dispatch trace_context in teams.add_task payload (#827)`

### Task 4: Desk RPC `cowork.workflows.list` / `cowork.dispatch` / `cowork.run.status`

**Files:**
- Modify: `fusion_cowork/server/desk_rpc.py` — register three methods in the handler map; `cowork.dispatch` creates a lazily-constructed `RunRegistry(self._get_engine(), self._event_emitter)` (imported from `web_api`) stored on the server instance; reuse `TemplateManager().template_to_workflow`; `cowork.run.status` reads `registry.get(run_id)` + deck FSM state via `CoworkRunStateStore(run_id=run_id)` load (include `deck_state` only when a state file exists).
- Test: `tests/test_issue_827_cowork_dispatch.py`

**Interfaces:**
- Consumes: Task 1 templates, Task 2 record field. `RunRegistry.start` / `.get`.
- Produces:
  - `cowork.workflows.list {}` → `{"workflows": [{"workflow_id", "name", "description", "category"}...], "count": N}` — builtin templates with a `workflow` body, ⊇ the three first-batch ids.
  - `cowork.dispatch {workflow_id, params, trace_context}` → `{"run_id", "status", "events_url", "trace_id"}`; unknown id → `{"error": "...", "code": "unknown_workflow"}` (fail visible); non-dict trace_context → `{"error": "...", "code": "bad_request"}`.
  - `cowork.run.status {run_id}` → `{"run_id", "status", "deck_state", "trace_context"}`; unknown run → `{"error": "...", "code": "run_not_found"}`.

- [ ] **Step 1: Write failing tests** — construct `DeskRPCServer` with a stub engine (pattern from existing desk_rpc tests, e.g. `tests/test_desk_rpc.py` fixture) and call handlers directly:
  - `test_desk_workflows_lists_first_batch`: `await rpc._handle_cowork_workflows_list({})` → count ≥ 3, ids present.
  - `test_desk_dispatch_starts_background_run`: dispatch `multi_step_research` with a stub engine whose `execute` returns a canned successful result → response has `run_id`, `events_url`; registry `get(run_id)` record exists with `trace_context` echo.
  - `test_desk_dispatch_unknown_workflow`: code `unknown_workflow`.
  - `test_desk_run_status_returns_deck_state`: after inserting a fake deck state file via `CoworkRunStateStore(run_id=rid).save(<DeckJobState with state=JobState.GATE_RESEARCH>)` into a temp `FUSION_COWORK_WEB_DIR` → `status.deck_state == "GATE_RESEARCH"`.
  - `test_desk_run_status_unknown_run`: code `run_not_found`.
- [ ] **Step 2: Run, verify RED** — method not in handler map.
- [ ] **Step 3: Implement** the three handlers + registration entries; `events_url` shared helper `_events_url(run_id)` reading `FUSION_COWORK_WEB_URL` (module-level function in `desk_rpc.py`, `.rstrip("/")`).
- [ ] **Step 4: Run, verify GREEN** — new tests + `pytest tests/test_desk_rpc.py tests/test_issue_823_deck_site_dispatch.py -q`.
- [ ] **Step 5: Commit** — `feat(rpc): cowork.workflows.list / cowork.dispatch / cowork.run.status (#827)`

### Task 5: gates + docs wrap

**Files:**
- Modify: none beyond lint fixes.

- [ ] **Step 1:** `ruff check fusion_cowork/ tests/ && ruff format --check fusion_cowork/ tests/` — clean (fix if not).
- [ ] **Step 2:** `python scripts/check_claims.py` — passed; `python ci/validate_docs.py --root . --product fusion-cowork --class platform --entry service --skip-dirs ".git,.venv,.pytest_cache,.ruff_cache,.atomcode,.remember,.claude,node_modules,browser,logs,fusion_cowork.egg-info,skills,web/node_modules"` — ERROR 0.
- [ ] **Step 3:** Full default suite `python -m pytest tests/ -m "not slow and not chaos and not postgres" -q -p no:cacheprovider` → exit 0, 0 FAILED.
- [ ] **Step 4:** Commit any lint fallout — `chore: lint fallout for #827 batch` (only if needed).

## Self-review

- Spec coverage: registry (T1), dispatch HTTP (T2), trace_context passthrough (T2+T3), status (T4), fail-visible (T2/T4 tests), workflows.list (T4). `cowork.run.status` JobState mapping via `CoworkRunStateStore` (T4).
- Type consistency: `trace_context` dict everywhere; `events_url` helper shared shape in T2/T4; template param names match between T1 definitions and T2/T4 test payloads.
- Proportion: plan ~1/6 the length of the surfaces it touches; no bodies beyond exact template dicts and route signature decisions.
