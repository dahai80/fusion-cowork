# issue #902 (P7 settlement, flow#8 consumer): factory-ring DAG template delegating to
# the flow#8 node capabilities — scout -> guard admit -> G1 -> bid -> build -> deliver
# -> accept -> watch. Offline acceptance on fixtures + httpx-level monkeypatched
# adapters: guard material gate admit/blocked paths, evidence at every boundary,
# blocked/unknown states fail visible. P1A/P1B: nodes never register run.dispatch.

from __future__ import annotations

import asyncio
import json

import pytest

from fusion_cowork.engine import PermissionLevel, PermissionManager
from fusion_cowork.engine.node import NodeRegistry, NodeStatus
from fusion_cowork.engine.workflow import WorkflowEngine, WorkflowStatus
from fusion_cowork.templates.template_manager import TemplateManager

RING_STAGES = ("scout", "admit", "bid", "build", "deliver", "accept", "watch")
PROJECT_REF = "proj-ring-1"


def _make_fixtures(tmp_path, stages=RING_STAGES):
    fixtures = tmp_path / "ring-fixtures"
    fixtures.mkdir(parents=True, exist_ok=True)
    for stage in stages:
        (fixtures / f"{stage}.json").write_text(
            json.dumps({"ref": PROJECT_REF, "stage": stage, "ok": True}), encoding="utf-8"
        )
    return fixtures


def _pm(monkeypatch):
    for key in (
        "FUSION_GUARD_ENABLED",
        "FUSION_COWORK_HITL_PAUSE",
        "FUSION_COWORK_HITL_TIMEOUT",
        "FUSION_FACTORY_API_URL",
        "FUSION_GUARD_URL",
        "FUSION_EVIDENCE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    return PermissionManager(level=PermissionLevel.CONFIRM)


def _workflow_from_template(template_id, param_values=None):
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    wf = TemplateManager().template_to_workflow(template_id, param_values=param_values)
    assert wf is not None
    return wf


async def _wait_hitl(engine, exec_id, pm, tool, timeout=5.0):
    # hitl_pending flips True before the pause is fully observable and stays True
    # briefly after resolve_hitl (run resumes async) — poll for BOTH the engine
    # pause state AND the matching pending approval card (issue #899 lesson)
    for _ in range(int(timeout * 50)):
        if engine.hitl_pending(exec_id):
            for entry in pm.list_pending():
                if entry.get("tool_name") == tool:
                    return entry["action_id"]
        await asyncio.sleep(0.02)
    return None


def _read_evidence(fixtures):
    path = fixtures / "evidence.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestTemplateShape:
    def test_ring_template_registered_with_eight_stages(self):
        from fusion_cowork.nodes import import_all_nodes

        import_all_nodes()
        tpl = TemplateManager().get_template("factory_ring")
        assert tpl is not None
        nodes = tpl["workflow"]["nodes"]
        # 2026-12-28 operator decision: the G1 approval must see the prepared
        # bid material — the bid stage (quote preparation) now runs BEFORE the
        # gate, and the gate is the single human stop of the ring.
        assert [n["name"] for n in nodes] == [
            "factory_scout",
            "factory_admit",
            "factory_bid",
            "factory_gate",
            "factory_build",
            "factory_deliver",
            "factory_accept",
            "factory_watch",
        ]
        assert len(tpl["workflow"]["edges"]) == 7

    def test_ring_bid_stage_continues_past_unauthorized_execution(self):
        # The ring is tenant-level: factory-ai's bid stage needs a bound
        # project id the tenant dispatch does not carry. With the gate moved
        # after the bid stage, an unauthorized/failed bid execution must not
        # kill the loop before the gate — the bid step records the denial and
        # the run continues to the single G1 stop.
        from fusion_cowork.nodes import import_all_nodes

        import_all_nodes()
        tpl = TemplateManager().get_template("factory_ring")
        bid = next(n for n in tpl["workflow"]["nodes"] if n["name"] == "factory_bid")
        assert bid["config"].get("continue_on_error") is True
        gate = next(n for n in tpl["workflow"]["nodes"] if n["name"] == "factory_gate")
        assert gate["config"].get("continue_on_error", False) is False

    def test_ring_template_assembles_executable_workflow(self, tmp_path):
        wf = _workflow_from_template(
            "factory_ring",
            {"fixtures_dir": str(tmp_path), "project_ref": PROJECT_REF, "guard_url": ""},
        )
        assert len(wf.nodes) == 8
        admit = next(n for n in wf.nodes.values() if n.name == "factory_admit")
        assert admit.config.params.get("guard_url") == ""

    def test_main_loop_template_still_registered(self):
        # issue #899 regression: the ring template is additive, the main loop stays
        assert TemplateManager().get_template("factory_main_loop") is not None


class TestFixtureRun:
    async def test_full_ring_runs_end_to_end_on_fixtures(self, tmp_path, monkeypatch):
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template("factory_ring", {"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF})
        exec_id = "run-902-ring"
        task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
        # single human stop: the G1 gate, now positioned after the bid stage.
        # The bid node stays HIGH_RISK but the ring marks it continue_on_error:
        # its denial is recorded as a step and the loop reaches the gate.
        action_id = await _wait_hitl(eng, exec_id, pm, "factory_gate")
        assert action_id
        assert await pm.confirm_guard(action_id, approved=True, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, True)
        execution = await asyncio.wait_for(task, timeout=10)
        # the denied bid execution marks the run completed_with_denials: the
        # loop finishes, the denial stays visible
        assert execution.status == WorkflowStatus.COMPLETED_WITH_DENIALS
        bid_steps = [s for s in execution.steps if s.node_name == "factory_bid"]
        assert [s.status for s in bid_steps] == [NodeStatus.DENIED]
        watch_steps = [s for s in execution.steps if s.node_name == "factory_watch"]
        assert [s.status for s in watch_steps] == [NodeStatus.SUCCESS]
        events = _read_evidence(fixtures)
        kinds = [e["kind"] for e in events]
        assert kinds == [
            "factory.stage",
            "factory.stage",
            "factory.gate",
            "factory.stage",
            "factory.stage",
            "factory.stage",
            "factory.stage",
        ]
        stages = [e["facts"]["stage"] for e in events if e["kind"] == "factory.stage"]
        assert stages == ["scout", "admit", "build", "deliver", "accept", "watch"]

    async def test_guard_blocked_scope_fails_visible_with_reject_evidence(self, tmp_path, monkeypatch):
        import fusion_cowork.nodes.factory.factory_nodes as fn

        pm = _pm(monkeypatch)
        # no admit.json — the explicit guard_url param routes admit to the guard gate
        fixtures = _make_fixtures(tmp_path, stages=("scout",))
        posted = []

        async def fake_post(url, payload, timeout=10.0):
            posted.append((url, payload))
            return {"decision": "blocked_scope", "reason": "restricted"}

        monkeypatch.setattr(fn, "_post_json", fake_post)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template(
            "factory_ring",
            {"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF, "guard_url": "http://guard.test"},
        )
        execution = await eng.execute(wf, execution_id="run-902-blocked")
        assert execution.status == WorkflowStatus.FAILED
        admit_steps = [s for s in execution.steps if s.node_name == "factory_admit"]
        assert admit_steps and admit_steps[-1].status == NodeStatus.FAILED
        assert "blocked" in (admit_steps[-1].error or "")
        # the reject evidence event is recorded BEFORE the visible failure
        events = _read_evidence(fixtures)
        assert events[-1]["kind"] == "factory.stage"
        assert events[-1]["facts"]["stage"] == "admit"
        assert events[-1]["facts"]["decision"] == "blocked_scope"
        assert events[-1]["facts"]["reason"] == "restricted"
        # no mutation stages ran
        done_stages = [e["facts"].get("stage") for e in events if e["kind"] == "factory.stage"]
        for stage in ("bid", "build", "deliver", "accept", "watch"):
            assert stage not in done_stages
        assert posted and posted[0][0] == "http://guard.test/v1/admit/material"

    async def test_guard_unknown_decision_fails_visible(self, tmp_path, monkeypatch):
        import fusion_cowork.nodes.factory.factory_nodes as fn

        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path, stages=("scout",))

        async def fake_post(url, payload, timeout=10.0):
            return {"decision": "maybe"}

        monkeypatch.setattr(fn, "_post_json", fake_post)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template(
            "factory_ring",
            {"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF, "guard_url": "http://guard.test"},
        )
        execution = await eng.execute(wf, execution_id="run-902-unknown")
        assert execution.status == WorkflowStatus.FAILED
        admit_steps = [s for s in execution.steps if s.node_name == "factory_admit"]
        assert admit_steps and "unknown decision" in (admit_steps[-1].error or "")


class TestGuardLiveAdmit:
    async def test_guard_admit_posts_material_contract(self, tmp_path, monkeypatch):
        import fusion_cowork.nodes.factory.factory_nodes as fn

        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        posted = []

        async def fake_post(url, payload, timeout=10.0):
            posted.append((url, payload))
            if url.endswith("/v1/admit/material"):
                return {"decision": "admit", "admit_id": "adm-1"}
            return {}

        monkeypatch.setattr(fn, "_post_json", fake_post)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template(
            "factory_ring",
            {"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF, "guard_url": "http://guard.test"},
        )
        exec_id = "run-902-admit"
        task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
        # single human stop: the G1 gate after the bid stage (bid denial
        # continues, the gate is the ring's one approval point)
        action_id = await _wait_hitl(eng, exec_id, pm, "factory_gate")
        assert action_id
        assert await pm.confirm_guard(action_id, approved=True, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, True)
        execution = await asyncio.wait_for(task, timeout=10)
        # the denied bid execution marks the run completed_with_denials; the
        # admit assertion below is what this test protects
        assert execution.status == WorkflowStatus.COMPLETED_WITH_DENIALS
        admit_steps = [s for s in execution.steps if s.node_name == "factory_admit"]
        assert admit_steps and admit_steps[-1].status == NodeStatus.SUCCESS
        assert admit_steps[-1].output_data["result"] == {"decision": "admit", "admit_id": "adm-1"}
        assert posted[0][0] == "http://guard.test/v1/admit/material"
        body = posted[0][1]
        assert set(body.keys()) == {"tenant_id", "source", "kind", "facts"}
        # the admit evidence event carries the guard source
        events = _read_evidence(fixtures)
        admit_event = next(e for e in events if e["kind"] == "factory.stage" and e["facts"]["stage"] == "admit")
        assert admit_event["facts"]["source"] == "guard"

    async def test_factory_api_admit_carries_guard_material_defaults(self, tmp_path, monkeypatch):
        # Live-mode admit that routes through the factory-ai stage proxy must
        # send the same guard material contract as the direct guard path
        # (tenant_id/source/kind): the proxy forwards payload fields verbatim,
        # and a missing kind reaches fusion-guard as "" -> blocked_scope
        # unknown_scope (observed live 2026-12-26, run 0d2a1f7530a9).
        import fusion_cowork.nodes.factory.factory_nodes as fn
        from fusion_cowork.engine.node import NodeConfig

        posted = []

        async def fake_post(url, payload, timeout=10.0, headers=None):
            posted.append((url, payload))
            return {"result": {"decision": "admit", "admit_id": "adm-2"}}

        monkeypatch.setattr(fn, "_post_json", fake_post)
        monkeypatch.setenv("FUSION_FACTORY_API_URL", "http://factory.test")
        # #920: the evidence bearer token is resolved (and required) before any
        # HTTP call — without it the node fails visibly at evidence recording
        monkeypatch.setenv("FUSION_EVIDENCE_TOKEN", "test-token")

        node_cls = NodeRegistry.get("factory_admit")
        node = node_cls(
            config=NodeConfig(
                params={
                    "fixtures_dir": "",
                    "project_ref": PROJECT_REF,
                    "evidence_url": "http://evidence.test",
                    "payload": {"project_ref": PROJECT_REF},
                }
            )
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS
        admit_calls = [(u, b) for u, b in posted if u.endswith("/v1/factory/stages/admit")]
        assert admit_calls, "admit stage must call the factory-ai stage proxy"
        payload = admit_calls[0][1]["payload"]
        assert payload["tenant_id"] == "default"
        assert payload["source"] == "cowork-factory-ring"
        assert payload["kind"] == "acquisition_material"
        assert payload["facts"] == {"project_ref": PROJECT_REF}


class TestBoundaries:
    def test_ring_nodes_never_register_run_dispatch(self):
        from fusion_cowork.nodes import import_all_nodes

        import_all_nodes()
        for name in (
            "factory_scout",
            "factory_admit",
            "factory_gate",
            "factory_bid",
            "factory_build",
            "factory_deliver",
            "factory_accept",
            "factory_watch",
        ):
            assert NodeRegistry.get(name) is not None
        assert NodeRegistry.get("run_dispatch") is None


class TestStudioWorkStage:
    """Target architecture: work stages (bid/build/deliver/accept) drive
    agent-studio members directly via TeamCallNode helpers — factory-ai
    run.dispatch is retired from the execution path (user decision 2026-12-28)."""

    @staticmethod
    def _studio_env(monkeypatch):
        monkeypatch.delenv("FUSION_AGENT_STUDIO_URL", raising=False)
        monkeypatch.delenv("FUSION_AGENT_STUDIO_API_KEY", raising=False)

    @staticmethod
    def _patch_studio(monkeypatch, summary="quote draft ready"):
        import httpx

        from fusion_cowork.nodes.ecosystem import team_node

        calls = []
        receipt = {
            "schema": "team.execution.v1",
            "execution_id": "exe-1",
            "task_id": "task-1",
            "status_ref": "/v1/team-executions/exe-1",
        }

        def handler(request: httpx.Request) -> httpx.Response:
            method_path = (request.method, request.url.path)
            calls.append((method_path, json.loads(request.content) if request.content else {}))
            assert request.headers["x-api-key"] == "factory-team-test-key"
            if method_path == ("POST", "/v1/team-executions"):
                return httpx.Response(202, json={**receipt, "status": "pending"})
            if method_path == ("GET", receipt["status_ref"]):
                return httpx.Response(200, json={**receipt, "status": "completed"})
            if method_path == ("GET", f"{receipt['status_ref']}/result"):
                return httpx.Response(
                    200, json={**receipt, "status": "completed", "summary": summary, "artifact_refs": ["art-9"]}
                )
            pytest.fail(f"Unexpected Studio operation: {method_path}")

        monkeypatch.setenv("FUSION_AGENT_STUDIO_URL", "http://studio.test")
        monkeypatch.setenv("FUSION_STUDIO_TEAM_EXECUTION_API_KEY", "factory-team-test-key")
        monkeypatch.setattr(
            team_node,
            "loopback_async_client",
            lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
        )
        return calls

    @staticmethod
    def _stage_node(stage, params):
        from fusion_cowork.nodes import import_all_nodes

        import_all_nodes()
        node = NodeRegistry.create(f"factory_{stage}", node_id=f"stage_{stage}")
        node.config.params = params
        return node

    async def test_bid_stage_runs_studio_member_and_records_evidence(self, tmp_path, monkeypatch):
        self._studio_env(monkeypatch)
        _pm(monkeypatch)
        fixtures = tmp_path / "ring-fixtures"
        fixtures.mkdir()
        calls = self._patch_studio(monkeypatch)
        payload = {
            "project_id": "ai-1234",
            "lead_id": "L1",
            "tenant_id": "factory-tenant",
            "source": "factory-input",
            "stage": "untrusted-stage",
            "requirements": {"units": 12},
        }
        node = self._stage_node(
            "bid",
            {
                "fixtures_dir": str(fixtures),
                "studio_url": "http://studio.test",
                "studio_team": "biz",
                "studio_member": "bidder",
                "payload": payload,
            },
        )
        from fusion_cowork.nodes.ecosystem.team_node import local_studio_access

        with local_studio_access(True):
            result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS, result.error
        assert "studio" in result.summary
        assert result.data["result"]["summary"] == "quote draft ready"
        assert result.data["result"]["artifact_ref"] == "art-9"
        assert [m for m, _ in calls] == [
            ("POST", "/v1/team-executions"),
            ("GET", "/v1/team-executions/exe-1"),
            ("GET", "/v1/team-executions/exe-1/result"),
        ]
        submitted = calls[0][1]
        assert submitted["member"] == "bidder"
        assert submitted["trace_context"] == {
            "source": "factory_ring",
            "stage": "bid",
            "factory_project_ref": "ai-1234",
            "lead_id": "L1",
        }
        assert submitted["brief"]["objective"] == "Execute factory ring stage bid"
        assert json.loads(submitted["detail"]) == payload
        evidence = _read_evidence(fixtures)
        assert evidence and evidence[-1]["kind"] == "factory.stage"
        assert evidence[-1]["facts"] == {"stage": "bid", "source": "studio", "payload": payload}

    async def test_stage_member_defaults_to_ledger_role(self, tmp_path, monkeypatch):
        # vocab unification: the default studio member is the ledger-role name
        # (bidder/builder/deliverer/acceptor), never the raw ring stage name —
        # the agent-studio business team names its members after the ledger roles.
        self._studio_env(monkeypatch)
        fixtures = tmp_path / "ring-fixtures"
        fixtures.mkdir()
        calls = self._patch_studio(monkeypatch)
        from fusion_cowork.nodes.factory.factory_nodes import STAGE_MEMBER, STUDIO_WORK_STAGES

        assert set(STAGE_MEMBER) == set(STUDIO_WORK_STAGES)
        assert STAGE_MEMBER == {"bid": "bidder", "build": "builder", "deliver": "deliverer", "accept": "acceptor"}
        node = self._stage_node(
            "build",
            {
                "fixtures_dir": str(fixtures),
                "studio_url": "http://studio.test",
                "studio_team": "biz",
                "payload": {"project_id": "ai-1234", "lead_id": "L1"},
            },
        )
        from fusion_cowork.nodes.ecosystem.team_node import local_studio_access

        with local_studio_access(True):
            result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS, result.error
        assert calls[0][1]["member"] == "builder"

    async def test_work_stage_refuses_factory_api_glue(self, tmp_path, monkeypatch):
        self._studio_env(monkeypatch)
        _pm(monkeypatch)
        fixtures = tmp_path / "ring-fixtures"
        fixtures.mkdir()
        node = self._stage_node(
            "build",
            {
                "fixtures_dir": str(fixtures),
                "factory_api_url": "http://factory.test",
                "payload": {"project_id": "ai-1234"},
            },
        )
        result = await node.execute({})
        assert result.status == NodeStatus.FAILED
        assert "run.dispatch" in (result.error or "")

    async def test_scout_stage_keeps_factory_api_read(self, tmp_path, monkeypatch):
        self._studio_env(monkeypatch)
        _pm(monkeypatch)
        fixtures = tmp_path / "ring-fixtures"
        fixtures.mkdir()
        import httpx

        posts = []

        def handler(request: httpx.Request) -> httpx.Response:
            posts.append(str(request.url))
            return httpx.Response(200, json={"ref": PROJECT_REF, "leads": []})

        transport = httpx.MockTransport(handler)
        orig_init = httpx.AsyncClient.__init__

        def patched_init(self, *args, **kwargs):
            kwargs.pop("transport", None)
            orig_init(self, *args, transport=transport, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
        node = self._stage_node(
            "scout",
            {
                "fixtures_dir": str(fixtures),
                "factory_api_url": "http://factory.test",
                "payload": {},
            },
        )
        result = await node.execute({})
        assert result.status == NodeStatus.SUCCESS, result.error
        assert "factory-api" in result.summary
        assert posts and posts[0].endswith("/v1/factory/stages/scout")


class TestPerProjectBinding:
    """Task: per-project ring dispatch — the template carries project_id (factory-ai
    ai-XXXX) and lead_id into every stage payload, plus studio team config for the
    agent-studio direct work stages."""

    def test_template_params_declared(self):
        tpl = TemplateManager().get_template("factory_ring")
        props = tpl["params"]["properties"]
        for key in ("project_id", "lead_id", "studio_team", "studio_member"):
            assert key in props, f"missing template param {key}"

    def test_param_values_bind_project_into_stage_payloads(self):
        wf = _workflow_from_template(
            "factory_ring",
            {
                "project_ref": "proj-1",
                "project_id": "ai-1234",
                "lead_id": "lead-9",
                "studio_team": "biz",
                "fixtures_dir": "",
            },
        )
        by_id = wf.nodes
        bid_params = by_id["stage_bid"].config.params
        assert bid_params["payload"]["project_id"] == "ai-1234"
        assert bid_params["payload"]["lead_id"] == "lead-9"
        assert bid_params["studio_team"] == "biz"
        # ledger-read stages carry the same binding so evidence is attributable
        assert by_id["stage_scout"].config.params["payload"]["project_id"] == "ai-1234"
        # G1 gate evidence carries the project binding too
        assert by_id["gate_g1"].config.params["project_id"] == "ai-1234"

    def test_defaults_leave_placeholder_free_fixture_mode(self):
        wf = _workflow_from_template("factory_ring", {"fixtures_dir": "", "project_ref": ""})
        bid_params = wf.nodes["stage_bid"].config.params
        assert bid_params["payload"].get("project_id", "") == ""
        assert bid_params.get("studio_team", "") == ""
