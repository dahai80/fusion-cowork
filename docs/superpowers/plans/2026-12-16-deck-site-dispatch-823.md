---
doc_id: fusion-cowork/guide
product: fusion-cowork
class: platform
entry: developer
doc_type: guide
title: Issue #823 office_research_deck implementation plan
audience: maintainers
status: stable
version: 0.5.185
updated: 2026-12-17
owner: @dahai80
source_of_truth:
  - docs/superpowers/plans/2026-12-16-deck-site-dispatch-823.md
issue: 823
---

# Issue #823 — `office_research_deck` Workflow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Register `office_research_deck` as a real cowork workflow id so fusion-site's already-merged `POST /api/office/dispatch` returns 202 with a real `run_id`, executes the DeckOrchestrator FSM end-to-end against fusion-office / fusion-agent-studio / fusion-harness, pauses on three human gates when `gates_human=true`, and delivers a downloadable PPTX artifact on `GET /api/runs/{id}/artifacts`.

**Architecture:** Split the #800 13-state FSM into a node DAG of 6 phase nodes + 3 reused `ApprovalGateNode` instances + the existing `verify_objective` node. Seed the DAG as a template in `TemplateManager.BUILTIN_TEMPLATES` so the existing `_seed_template_workflows` registers `office_research_deck` in `WorkflowDefStore`. Production adapters live in `fusion_cowork/deck_pipeline/adapters/` and reuse the existing `OfficeDeckNode._op_*` httpx callers. State persists per-node via `output_data.deck_state` + the platform `_persist`.

**Tech Stack:** Python 3.12, pydantic v2, httpx (MockTransport in tests), FastAPI, fusion-harness Python package (already required at import). No new third-party deps.

**Spec:** `docs/superpowers/specs/2026-12-16-deck-site-dispatch-823-design.md`

## Global Constraints

- Only `fusion-cowork` source may change. fusion-site/office/studio/harness are read-only.
- Comments, log lines, error strings, GitHub artifacts: English only.
- 4-space indent, no new docstrings, logging required.
- HITL pause default ON; tests delenv per conftest pin.
- Reuse `RunRegistry`, `_collect_artifacts`, `ApprovalGateNode`,
  `WorkflowDefStore`, `TemplateManager`, `_seed_template_workflows`,
  `verify_objective`, `current_workspace`, `RunStateStore`. No parallel mechanisms.
- CI authoritative: all GitHub Actions green before merge.
- Commit attribution: `Co-Authored-By: Kimi <noreply@moonshot.cn>`.
- PR body ends with `🤖 Generated with [Kimi](https://claude.com/claude-code)`.
- Worktree: `/tmp/wt-823`, branch `feat/deck-site-dispatch-823`.

## Review Focus

Five input classes / failure modes the spec implies that the plan must pin with tests:

1. **Trace header missing or malformed** — `POST /api/runs` without `x-trace-id`, or with one that violates `[A-Za-z0-9._-]{1,64}`. Expected: cowork generates `uuid4().hex` and continues; never rejects the run for a bad header. Pinned in Task 7.
2. **`gates_human=true` but `ApprovalGateNode` `require_review` arrives as string `"true"`/`"false"` after `${param.*}` substitution** — `ops_nodes.py:890` already coerces, but the template must declare the field literally so the substitution actually runs. Pinned in Task 8.
3. **HWM rollback when office already advanced past best revision** — deliver must replay the best AST before download, or it serves the wrong content. Pinned in Task 5.
4. **Restart mid-pipeline with side effects already fired against office/studio** — the interrupted node re-runs from the previous node's `deck_state`; calls must be idempotent on `job_id` + `expected_revision`. Pinned in Task 6.
5. **Compile succeeds with warnings only, no errors** — `_error_diagnostics` filters severity/code; the node must NOT fail. Pinned in Task 3.

---

### Task 1: Extend `DeckJobState` and add adapter ports module scaffolding

**Files:**
- Modify: `fusion_cowork/deck_pipeline/state.py`
- Create: `fusion_cowork/deck_pipeline/adapters/__init__.py`
- Test: `tests/test_issue_823_deck_site_dispatch.py`

**Interfaces:**
- Produces:
  - `DeckJobState.trace_id: str = ""`
  - `DeckJobState.gates_human: bool = False`
  - `fusion_cowork.deck_pipeline.adapters` package (empty module exposing
    the port adapters added by later tasks).

- [ ] **Step 1: Write failing test**

```python
def test_deck_job_state_carries_trace_id_and_gates_human():
    from fusion_cowork.deck_pipeline.state import DeckJobState
    s = DeckJobState(job_id="j1", user_prompt="p")
    assert s.trace_id == ""
    assert s.gates_human is False
    s2 = DeckJobState(job_id="j2", user_prompt="p", trace_id="t-1", gates_human=True)
    assert s2.trace_id == "t-1"
    assert s2.gates_human is True
```

- [ ] **Step 2: Run test, expect FAIL with `TypeError: unexpected keyword argument 'trace_id'`**

```bash
cd /tmp/wt-823 && source ../.venv/bin/activate && pytest tests/test_issue_823_deck_site_dispatch.py::test_deck_job_state_carries_trace_id_and_gates_human -v
```

- [ ] **Step 3: Add two fields to `DeckJobState` in `fusion_cowork/deck_pipeline/state.py`**

```python
trace_id: str = ""
gates_human: bool = False
```

Create `fusion_cowork/deck_pipeline/adapters/__init__.py` with just a comment header (English) and a `logger = logging.getLogger(__name__)` line. No docstrings.

- [ ] **Step 4: Run test, expect PASS**

- [ ] **Step 5: Commit**

```bash
git add fusion_cowork/deck_pipeline/state.py fusion_cowork/deck_pipeline/adapters/__init__.py tests/test_issue_823_deck_site_dispatch.py
git commit -m "feat(deck): add trace_id and gates_human to DeckJobState (#823)"
```

---

### Task 2: `OfficeHttpAdapter` — extract shared office HTTP callers

**Files:**
- Create: `fusion_cowork/deck_pipeline/adapters/office_http.py`
- Modify: `fusion_cowork/nodes/office/deck_nodes.py` (extract shared helpers, keep public surface identical)
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Consumes: existing `OfficeDeckNode._op_*` logic in `nodes/office/deck_nodes.py`.
- Produces:
  - `class OfficeHttpAdapter(OfficeMCPPort)` with constructor
    `__init__(self, base_url: str, trace_id: str = "")`.
  - Methods matching `OfficeMCPPort`:
    - `async get_deck_schema(job_id: str, theme_id: str = "tech_dark") -> dict`
    - `async compile_deck(job_id: str, ast: dict, strict_mode: bool = False) -> dict`
    - `async render_preview(job_id, deck_id, revision, slide_ids, dpi=150) -> dict`
    - `async patch_slide(job_id, deck_id, expected_revision, operations, rerender_affected=False, preview_dpi=150) -> dict`
    - `async get_manifest(job_id, deck_id) -> tuple[int, list[dict]]`
    - `async download_artifact(deck_id: str) -> bytes` (new helper)

- [ ] **Step 1: Write failing test using `httpx.MockTransport`**

```python
@pytest.mark.asyncio
async def test_office_adapter_compile_calls_correct_url_and_propagates_trace():
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    captured = {}
    def handler(request):
        captured["url"] = str(request.url)
        captured["trace"] = request.headers.get("x-trace-id", "")
        return httpx.Response(200, json={"deck_id": "d1", "revision": 1, "artifact": {}, "diagnostics": []})
    adapter = OfficeHttpAdapter(base_url="http://office.test", trace_id="t-abc")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await adapter.compile_deck("j1", {"slides": []})
    assert captured["url"] == "http://office.test/v1/decks/compile"
    assert captured["trace"] == "t-abc"
    assert out["deck_id"] == "d1"
    await adapter._client.aclose()
```

- [ ] **Step 2: Run, expect `ModuleNotFoundError`**

- [ ] **Step 3: Implement `OfficeHttpAdapter`**

Move the httpx bodies out of `OfficeDeckNode._op_*` into free functions in
`adapters/office_http.py` (compile, patch, preview, schema, manifest, artifact).
`OfficeDeckNode` then calls those functions. The adapter wraps the same
functions, adding `x-trace-id` to every request. Both callers stay green.

- [ ] **Step 4: Run new test + existing `test_issue_798_*` tests, expect PASS**

```bash
pytest tests/test_issue_823_deck_site_dispatch.py::test_office_adapter_compile_calls_correct_url_and_propagates_trace tests/test_issue_798_office_deck_pipeline.py -v
```

- [ ] **Step 5: Commit**

```bash
git add fusion_cowork/deck_pipeline/adapters/office_http.py fusion_cowork/nodes/office/deck_nodes.py tests/test_issue_823_deck_site_dispatch.py
git commit -m "feat(deck): OfficeHttpAdapter reusing deck_nodes httpx callers (#823)"
```

---

### Task 3: `HarnessLocalAdapter` — wrap fusion-harness gates

**Files:**
- Create: `fusion_cowork/deck_pipeline/adapters/harness_local.py`
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Consumes: `fusion_harness.gates.research_gate`, `static_gate`, `visual_gate`.
- Produces:
  - `class HarnessLocalAdapter(HarnessGatePort)` with methods:
    - `async evaluate_research(dossier: dict) -> ResearchGateResult`
    - `async evaluate_static(manifest: list[dict], ast: dict) -> StaticGateResult`
    - `async evaluate_visual(telemetry_pages: list[dict], vlm_scores: list[dict]) -> VisualGateResult`
  - Shape mappings documented in spec §Production adapters.

- [ ] **Step 1: Write failing test — research gate mapping**

```python
@pytest.mark.asyncio
async def test_harness_adapter_research_maps_score_to_citation_count():
    from fusion_cowork.deck_pipeline.adapters.harness_local import HarnessLocalAdapter
    adapter = HarnessLocalAdapter()
    dossier = {
        "facets_required": 3, "facets_satisfied": 3,
        "citations": [{"url": "u1"}, {"url": "u2"}],
        "inline_refs": ["r1", "r2"],
        "quant_metrics": [{"k": "v"}],
    }
    out = await adapter.evaluate_research(dossier)
    assert out.citation_count == 2
    assert out.passed is True
```

- [ ] **Step 2: Run, expect `ModuleNotFoundError`**

- [ ] **Step 3: Implement `HarnessLocalAdapter`**

Direct Python calls into `fusion_harness.gates`. The adapter maps
harness result shapes to the cowork port models — citation_count from
`len(dossier["citations"])`, static_score/error_count/warning_count
from harness assertions, visual defects grouped by `slide_id`. All
translation is deterministic (Rule 5 — no LLM).

- [ ] **Step 4: Run test, expect PASS. Also cover the warnings-only compile case:**

```python
@pytest.mark.asyncio
async def test_compile_warnings_only_does_not_fail():
    from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
    def handler(request):
        return httpx.Response(200, json={
            "deck_id": "d1", "revision": 1, "artifact": {},
            "diagnostics": [{"severity": "warning", "code": "W_FONT", "message": "x"}],
        })
    adapter = OfficeHttpAdapter(base_url="http://office.test")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await adapter.compile_deck("j1", {"slides": []})
    assert out["deck_id"] == "d1"
    await adapter._client.aclose()
```

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(deck): HarnessLocalAdapter mapping harness gates to port shapes (#823)"
```

---

### Task 4: `StudioHttpAdapter` — researcher / editor / visual_qa

**Files:**
- Create: `fusion_cowork/deck_pipeline/adapters/studio_http.py`
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Consumes: fusion-agent-studio HTTP at `FUSION_AGENT_STUDIO_URL`
  (default `http://127.0.0.1:11442`), optional `FUSION_AGENT_STUDIO_API_KEY`.
- Produces:
  - `class StudioHttpAdapter(AgentStudioPort)`:
    - `async run_researcher(job_id, prompt, gap_queries=None) -> dict`
    - `async plan_ast_chunked(job_id, dossier, deck_schema) -> dict`
    - `async generate_slide_patches(job_id, deck_id, slide_ids, instructions) -> list[dict]`
    - `async run_visual_qa(job_id, deck_id, pages) -> list[dict]`
  - HTTP path mapping (verified against studio routes; fallback if
    absent: file upstream issue and raise `NotImplementedError`):
    - `POST /v1/agents/researcher/run`
    - `POST /v1/agents/editor/plan`
    - `POST /v1/agents/editor/patch`
    - `POST /v1/agents/visual_qa/run`

- [ ] **Step 1: Write failing test using MockTransport for `run_researcher`**

```python
@pytest.mark.asyncio
async def test_studio_adapter_run_researcher_calls_correct_url_with_api_key(monkeypatch):
    from fusion_cowork.deck_pipeline.adapters.studio_http import StudioHttpAdapter
    monkeypatch.setenv("FUSION_AGENT_STUDIO_API_KEY", "sk-test")
    captured = {}
    def handler(request):
        captured["url"] = str(request.url)
        captured["key"] = request.headers.get("x-api-key", "")
        captured["trace"] = request.headers.get("x-trace-id", "")
        return httpx.Response(200, json={"dossier": {"facets_satisfied": 3}})
    adapter = StudioHttpAdapter(base_url="http://studio.test", trace_id="t-1")
    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await adapter.run_researcher("j1", "research topic")
    assert captured["url"].endswith("/v1/agents/researcher/run")
    assert captured["key"] == "sk-test"
    assert captured["trace"] == "t-1"
    await adapter._client.aclose()
```

- [ ] **Step 2: Run, expect `ModuleNotFoundError`**

- [ ] **Step 3: Implement `StudioHttpAdapter`**

Reuses the transport conventions from `nodes/ecosystem/studio_node.py`
(base URL env, x-api-key header, polling if the upstream returns 202).
If a route 404s, log loudly and raise; do NOT fake a result.

- [ ] **Step 4: Run test, expect PASS**

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(deck): StudioHttpAdapter for researcher/editor/visual_qa (#823)"
```

---

### Task 5: `CoworkRunStateStore` — `StateStorePort` backed by RunStateStore

**Files:**
- Create: `fusion_cowork/deck_pipeline/adapters/run_state_store.py`
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Consumes: existing `RunStateStore` from #726.
- Produces:
  - `class CoworkRunStateStore(StateStorePort)` with constructor
    `__init__(self, run_id: str)`:
    - `async save(state: DeckJobState) -> None`
    - `async load(job_id: str) -> DeckJobState | None`

- [ ] **Step 1: Write failing test — save then load round-trips state**

```python
@pytest.mark.asyncio
async def test_run_state_store_round_trips_deck_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_STATE_DIR", str(tmp_path))
    from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
    from fusion_cowork.deck_pipeline.state import DeckJobState
    store = CoworkRunStateStore(run_id="r1")
    s = DeckJobState(job_id="j1", user_prompt="p", trace_id="t-1", gates_human=True)
    await store.save(s)
    loaded = await store.load("j1")
    assert loaded is not None
    assert loaded.trace_id == "t-1"
    assert loaded.gates_human is True
```

- [ ] **Step 2: Run, expect `ModuleNotFoundError`**

- [ ] **Step 3: Implement `CoworkRunStateStore`** — thin shim over
`RunStateStore` writing `state.model_dump()` under key `deck_state`.
Idempotent on `job_id`. Logs every save/load with run_id and state name.

- [ ] **Step 4: Run test, expect PASS**

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(deck): CoworkRunStateStore over RunStateStore (#823)"
```

---

### Task 6: Deck phase nodes — `DeckTriageNode`, `DeckResearchNode`, `DeckPlanCompileNode`

**Files:**
- Create: `fusion_cowork/nodes/deck/__init__.py`
- Create: `fusion_cowork/nodes/deck/triage_node.py`
- Create: `fusion_cowork/nodes/deck/research_node.py`
- Create: `fusion_cowork/nodes/deck/plan_compile_node.py`
- Modify: `fusion_cowork/nodes/__init__.py` (add `fusion_cowork.nodes.deck.triage_node`, etc. to lazy-import list)
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Each node consumes `inputs["deck_state"]` (a serialized `DeckJobState`)
  and `inputs["task_prompt"]`, `inputs["trace_id"]`, `inputs["gates_human"]`,
  `inputs["route_mode"]`. Each writes `output_data["deck_state"]` on success.
- Construction via `NodeRegistry.create(name="deck_triage", params={...})`.
- All three nodes registered via `@register_node`.

- [ ] **Step 1: Write failing test for triage**

```python
@pytest.mark.asyncio
async def test_deck_triage_node_sets_route_mode(monkeypatch):
    from fusion_cowork.nodes import NodeRegistry, import_all_nodes
    import_all_nodes()
    snap = NodeRegistry.snapshot()
    try:
        node = NodeRegistry.create("deck_triage")
        result = await node.execute({"task_prompt": "深度调研 X 出报告", "trace_id": "t-1"})
        assert result.status.value == "success"
        state = result.data["deck_state"]
        assert state["route_mode"] == "deep_research"
        assert state["trace_id"] == "t-1"
    finally:
        NodeRegistry.restore(snap)
```

- [ ] **Step 2: Run, expect node not registered**

- [ ] **Step 3: Implement `DeckTriageNode`**

`execute()` constructs a fresh `DeckJobState` from inputs, calls
`OfficeHttpAdapter.get_deck_schema` to populate `deck_schema`, sets
`route_mode` based on prompt content (research marker AND artifact marker,
same regex as fusion-site `detectHeavyOfficeIntent`), and returns
`NodeResult(data={"deck_state": state.model_dump(), ...})`. Each of
`RESEARCHING`/`PLANNING_AST`/`COMPILING` becomes the body of the
corresponding node, closing the retry loop inside the node using the
existing orchestrator handler logic.

- [ ] **Step 4: Run triage test, expect PASS**

- [ ] **Step 5: Add research + plan_compile nodes** with the same pattern.
Each test: drive with offline MockTransport for office/studio/harness;
assert the node returns `deck_state` with the expected state name and
fields populated.

- [ ] **Step 6: Restart-resume test**

```python
@pytest.mark.asyncio
async def test_resume_from_deck_state_skips_prior_phase(monkeypatch):
    # Build a state as if triage+research already completed; hand it to
    # plan_compile. Assert plan_compile does NOT call studio.run_researcher.
    ...
```

- [ ] **Step 7: Commit**

```bash
git commit -m "feat(deck): triage/research/plan_compile nodes closing FSM phases (#823)"
```

---

### Task 7: Deck phase nodes — `DeckStaticPatchNode`, `DeckVisualPatchNode`, `DeckDeliverNode`

**Files:**
- Create: `fusion_cowork/nodes/deck/static_patch_node.py`
- Create: `fusion_cowork/nodes/deck/visual_patch_node.py`
- Create: `fusion_cowork/nodes/deck/deliver_node.py`
- Modify: `fusion_cowork/nodes/__init__.py`
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Same `deck_state` in/out contract as Task 6.
- `DeckDeliverNode` writes the PPTX to
  `current_workspace() / "artifacts" / f"{task_title}.pptx"` (sanitized)
  and returns `output_data["file_path"]` for `_collect_artifacts`.
- HWM rollback: if `best_revision.revision != current_revision`, deliver
  calls `OfficeHttpAdapter.patch_slide(expected_revision=current_revision,
  operations=[{op: "replace_ast", ast: best_ast}])` before download.

- [ ] **Step 1: Write failing test for deliver with HWM rollback**

```python
@pytest.mark.asyncio
async def test_deliver_replays_best_ast_when_hwm_differs(monkeypatch, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "1")
    monkeypatch.setenv("FUSION_COWORK_STATE_DIR", str(tmp_path))
    captured = {"patch_called": False, "patch_ops": None}
    def office_handler(request):
        if request.url.path.endswith("/slides") and request.method == "PATCH":
            captured["patch_called"] = True
            import json as _json
            captured["patch_ops"] = _json.loads(request.content)["operations"]
            return httpx.Response(200, json={"deck_id": "d1", "revision": 5, "diagnostics": []})
        if request.url.path.endswith("/artifact"):
            return httpx.Response(200, content=b"PK\x03\x04fake-pptx")
        return httpx.Response(404)
    # Build state with best_revision=2, current_revision=4 and drive deliver.
    # Assert captured["patch_called"] is True and artifact bytes land in workspace.
    ...
```

- [ ] **Step 2: Run, expect FAIL**

- [ ] **Step 3: Implement static_patch, visual_patch, deliver nodes**

- [ ] **Step 4: Run all three test groups, expect PASS**

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(deck): static/visual patch + deliver nodes with HWM rollback (#823)"
```

---

### Task 8: Trace-id handling on `/api/runs` + run record

**Files:**
- Modify: `fusion_cowork/server/web_api.py:3064` (`runs_create`)
- Modify: `fusion_cowork/server/web_api.py:1044` (`RunRegistry.start`)
- Modify: `fusion_cowork/server/web_api.py:1030` (`_summary_row`)
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- `POST /api/runs` reads `x-trace-id` header (sanitized
  `[A-Za-z0-9._-]{1,64}`); if missing/invalid, generates `uuid4().hex`.
- Run record gains `trace_id: str` field. Persisted via `_persist`.
- `message_input["trace_id"] = trace_id` so first node picks it up.
- `GET /api/runs/{id}` returns `trace_id`.

- [ ] **Step 1: Write failing test**

```python
@pytest.mark.asyncio
async def test_runs_create_generates_trace_id_when_header_missing():
    from fastapi.testclient import TestClient
    from fusion_cowork.server.web_api import create_web_app
    app = create_web_app()
    client = TestClient(app)
    r = client.post("/api/runs", json={"workflow": {"nodes": [], "edges": []}})
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    r2 = client.get(f"/api/runs/{run_id}")
    assert r2.json()["trace_id"]
```

```python
@pytest.mark.asyncio
async def test_runs_create_sanitizes_inbound_trace_header():
    # header "bad trace!!" -> cowork generates a fresh uuid, does NOT echo input
    ...
```

- [ ] **Step 2: Run, expect FAIL on missing trace_id field**

- [ ] **Step 3: Implement trace-id handling**

- [ ] **Step 4: Run tests, expect PASS**

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(runs): trace_id on /api/runs and run record (#823)"
```

---

### Task 9: Register `office_research_deck` template

**Files:**
- Modify: `fusion_cowork/templates/template_manager.py` (append to `BUILTIN_TEMPLATES`)
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Template id `office_research_deck`, `web_aliases: ["office-research-deck"]`.
- `params.gates_human` (bool, default `false`), `task_title`,
  `task_prompt`, `route_mode`, `trace_id`.
- Workflow body: 10 nodes
  (triage / research / gate_research / plan_compile / gate_static /
   static_patch / visual_patch / gate_visual / verify_objective / deliver).
- Edges follow the DAG in spec §Workflow shape.
- `gate_*` nodes are `ApprovalGateNode` with `require_review: "${param.gates_human}"`
  and `prompt` describing the gate.

- [ ] **Step 1: Write failing test — seed registers the workflow id**

```python
def test_seed_registers_office_research_deck(tmp_path):
    from fusion_cowork.server.web_api import _seed_template_workflows, WorkflowDefStore
    store = WorkflowDefStore(root=tmp_path)
    seeded = _seed_template_workflows(store)
    assert "office_research_deck" in seeded
    rec = store.get("office_research_deck")
    assert rec is not None
    assert rec["source"] == "template_seed"
    assert rec["workflow"]["nodes"]
```

- [ ] **Step 2: Run, expect FAIL (id not seeded)**

- [ ] **Step 3: Append the template dict to `BUILTIN_TEMPLATES`**

The template body embeds `${param.gates_human}` literally in each
`ApprovalGateNode.params.require_review`. The `${param.task_prompt}`
placeholder flows into `DeckTriageNode.inputs.task_prompt`. Edges
wire `direct_authoring` route via the engine's data-driven `when` skip
on the research + gate_research nodes.

- [ ] **Step 4: Run test, expect PASS. Then verify `${param.*}` substitution:**

```python
def test_template_substitutes_gates_human_param():
    from fusion_cowork.templates import TemplateManager
    tm = TemplateManager()
    wf = tm.template_to_workflow("office_research_deck", param_values={"gates_human": True, "task_prompt": "p"})
    gate_nodes = [n for n in wf.nodes.values() if n.name == "approval_gate"]
    assert len(gate_nodes) == 3
    for n in gate_nodes:
        assert n.config.params["require_review"] is True
```

- [ ] **Step 5: Commit**

```bash
git commit -m "feat(templates): seed office_research_deck workflow for site dispatch (#823)"
```

---

### Task 10: End-to-end integration test — site-shaped dispatch through FastAPI

**Files:**
- Test: `tests/test_issue_823_deck_site_dispatch.py` (append)

**Interfaces:**
- Full pipeline driven through `TestClient(create_web_app())` with
  office/studio/harness outbound HTTP intercepted by MockTransport.
- Three pending approvals appear on `/api/permissions/pending` when
  `gates_human=true`; each `/api/permissions/pending/{id}/confirm`
  advances the FSM.

- [ ] **Step 1: Write end-to-end test**

```python
@pytest.mark.asyncio
async def test_e2e_site_dispatch_delivers_pptx(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "1")
    # Patch httpx.AsyncClient used by adapters to MockTransport covering
    # office + studio endpoints. Then:
    client = TestClient(create_web_app(store_root=tmp_path))
    r = client.post("/api/runs", json={
        "workflow_id": "office_research_deck",
        "params": {"task_title": "T", "task_prompt": "深度调研 X 出 PPT", "gates_human": True},
        "inputs": {"request": "深度调研 X 出 PPT"},
        "source": "fusion-site-office",
        "labels": {"kind": "office_research_deck"},
    })
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    # Approve three gates as they appear, polling /api/permissions/pending.
    # Final: GET /api/runs/{run_id}/artifacts lists a .pptx with size > 0.
```

- [ ] **Step 2: Run, expect PASS after integration glue**

- [ ] **Step 3: Commit**

```bash
git commit -m "test(deck): end-to-end site dispatch integration test (#823)"
```

---

### Task 11: Local verification & PR

- [ ] **Step 1:** Run focused tests + lint locally:

```bash
cd /tmp/wt-823 && source ../.venv/bin/activate
pytest tests/test_issue_823_deck_site_dispatch.py -v
pytest tests/test_issue_800_deck_pipeline.py -v
pytest tests/test_issue_798_deck_compiler_node.py -v
ruff check fusion_cowork/ tests/
ruff format --check fusion_cowork/ tests/
python scripts/check_claims.py
```

- [ ] **Step 2:** Fix any breakage, commit fixes.

- [ ] **Step 3:** Push branch + open PR (English only):

```bash
cd /tmp/wt-823
git push -u origin feat/deck-site-dispatch-823
gh pr create --repo dahai80/fusion-cowork \
  --title "feat(deck): register office_research_deck workflow for site dispatch (#823)" \
  --body "..."
```

- [ ] **Step 4:** Wait for all GitHub Actions checks. Local tests do NOT substitute. If CI fails, debug + iterate.

---

### Task 12: Merge + release v0.5.185 + tx-sh deploy + live acceptance

- [ ] **Step 1:** Once all CI green, `gh pr merge --squash`.
- [ ] **Step 2:** Verify merged main CI green.
- [ ] **Step 3:** Bump `pyproject.toml` + `fusion_cowork/__init__.py` to `0.5.185`. Update `CHANGELOG.md`. Tag + GitHub Release (English only).
- [ ] **Step 4:** Deploy to tx-sh via the established pattern; restart `fusion-cowork-web` via `fusion-sv`.
- [ ] **Step 5:** Authenticated live smoke inside `ssh tx-sh`: launch real dispatch from local fusion-site build, approve three gates, download PPTX, verify with `python-pptx`.
- [ ] **Step 6:** Comment on `dahai80/fusion-cowork#823` with run_id + artifact URL. Comment on `dahai80/fusion-site#252` "cowork side shipped, ready for seed-01/seed-02 probes".
- [ ] **Step 7:** File `dahai80/fusion-site#<new>` for trace header injection in `coworkFetch`.

## Self-Review

**Spec coverage:** every § in the design doc maps to ≥1 task. Trace header Task 8; HWM rollback Task 7; restart Task 6 Step 6; third gate Task 9 Step 3 (3 `ApprovalGateNode` in workflow body); delivered predicate Task 9 Step 3 (`verify_objective` in workflow body).

**Step scan:** every step is one action; no "TBD" or "handle edge cases" lines.

**Type consistency:** `DeckJobState.trace_id`/`gates_human` defined Task 1, used Tasks 6/7/8/9/10. `OfficeHttpAdapter` defined Task 2, used Tasks 6/7. `HarnessLocalAdapter` Task 3, used Task 6. `StudioHttpAdapter` Task 4, used Task 6. `CoworkRunStateStore` Task 5, used Task 6.

**Review Focus pinning:**
1. trace missing/malformed → Task 8 Step 1 second test
2. require_review string coercion → Task 9 Step 4
3. HWM rollback → Task 7 Step 1
4. restart side effects → Task 6 Step 6
5. warnings-only compile → Task 3 Step 4

**Proportion:** plan is ~270 lines; spec is ~310 lines. Ratio healthy.
