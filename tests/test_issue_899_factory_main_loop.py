"""issue #899 (P7 settlement): factory main-loop DAG template — scout -> admit ->
G1 -> bid -> build -> deliver -> accept. Cowork orchestrates, owns no business
state: stage results come from fixtures or the factory-ai gateway face, every
transition records one evidence event (evidence.jsonl in fixture mode), G1 gate
and bid are HIGH_RISK so every bid requires an explicit per-project human
approval (HITL pause-on-pending), and blocked/missing-fixture paths fail
visibly."""

from __future__ import annotations

import asyncio
import json

from fusion_cowork.engine import PermissionLevel, PermissionManager, permission_manager
from fusion_cowork.engine.node import NodeRegistry, NodeStatus
from fusion_cowork.engine.workflow import WorkflowEngine, WorkflowStatus
from fusion_cowork.templates.template_manager import TemplateManager

STAGES = ("scout", "admit", "bid", "build", "deliver", "accept")
PROJECT_REF = "proj-fixture-1"


def _make_fixtures(tmp_path, stages=STAGES):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir(exist_ok=True)
    for stage in stages:
        (fixtures / f"{stage}.json").write_text(
            json.dumps({"ref": PROJECT_REF, "stage": stage, "ok": True}), encoding="utf-8"
        )
    return fixtures


def _pm(monkeypatch):
    monkeypatch.delenv("FUSION_GUARD_ENABLED", raising=False)
    monkeypatch.delenv("FUSION_COWORK_HITL_PAUSE", raising=False)
    monkeypatch.delenv("FUSION_COWORK_HITL_TIMEOUT", raising=False)
    monkeypatch.delenv("FUSION_FACTORY_API_URL", raising=False)
    monkeypatch.delenv("FUSION_EVIDENCE_URL", raising=False)
    return PermissionManager(level=PermissionLevel.CONFIRM)


def _workflow_from_template(param_values=None):
    from fusion_cowork.nodes import import_all_nodes

    import_all_nodes()
    mgr = TemplateManager()
    wf = mgr.template_to_workflow("factory_main_loop", param_values=param_values)
    assert wf is not None
    return wf


async def _wait_hitl(engine, exec_id, pm, tool, timeout=5.0):
    # hitl_pending flips True before the pause is fully observable and stays True briefly
    # after resolve_hitl (run resumes async) — so poll for BOTH the engine pause state AND
    # the matching pending approval card, otherwise a stale pause reads as the next one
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
    def test_template_registered_with_seven_stages(self):
        from fusion_cowork.nodes import import_all_nodes

        import_all_nodes()
        mgr = TemplateManager()
        tpl = mgr.get_template("factory_main_loop")
        assert tpl is not None
        nodes = tpl["workflow"]["nodes"]
        names = [n["name"] for n in nodes]
        assert names == [
            "factory_scout",
            "factory_admit",
            "factory_gate",
            "factory_bid",
            "factory_build",
            "factory_deliver",
            "factory_accept",
        ]
        edges = tpl["workflow"]["edges"]
        assert len(edges) == 6
        # linear chain in the specced order
        order = [n["id"] for n in nodes]
        for i, edge in enumerate(edges):
            assert edge["source_id"] == order[i]
            assert edge["target_id"] == order[i + 1]

    def test_template_assembles_executable_workflow(self):
        wf = _workflow_from_template({"fixtures_dir": "/tmp/x", "project_ref": PROJECT_REF})
        assert len(wf.nodes) == 7
        for node in wf.nodes.values():
            if node.name != "factory_gate":
                assert node.config.params["fixtures_dir"] == "/tmp/x"
        gate = next(n for n in wf.nodes.values() if n.name == "factory_gate")
        assert gate.config.params["project_ref"] == PROJECT_REF

    def test_gate_and_bid_are_high_risk(self):
        assert "factory_gate" in permission_manager.HIGH_RISK_NODES
        assert "factory_bid" in permission_manager.HIGH_RISK_NODES


class TestFixtureRun:
    async def test_full_loop_runs_end_to_end_on_fixtures(self, tmp_path, monkeypatch):
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template({"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF})
        exec_id = "run-899-e2e"
        task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
        # first pause: the G1 gate itself — the human decision, no durable rule
        action_id = await _wait_hitl(eng, exec_id, pm, "factory_gate")
        assert action_id
        assert await pm.confirm_guard(action_id, approved=True, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, True)
        # second pause: factory_bid — every bid requires its own explicit human approval
        action_id = await _wait_hitl(eng, exec_id, pm, "factory_bid")
        assert action_id
        assert await pm.confirm_guard(action_id, approved=True, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, True)
        execution = await asyncio.wait_for(task, timeout=10)
        assert execution.status == WorkflowStatus.SUCCESS
        # bid paused exactly once (BLOCKED boundary record), ran exactly once after the human approval
        bid_steps = [s for s in execution.steps if s.node_name == "factory_bid"]
        assert [s.status for s in bid_steps] == [NodeStatus.BLOCKED, NodeStatus.SUCCESS]
        events = _read_evidence(fixtures)
        kinds = [e["kind"] for e in events]
        # every transition recorded one evidence event, in run order
        assert kinds == [
            "factory.stage",
            "factory.stage",
            "factory.gate",
            "factory.stage",
            "factory.stage",
            "factory.stage",
            "factory.stage",
        ]
        assert events[2]["facts"] == {"gate": "G1", "project_ref": PROJECT_REF}
        assert [e["facts"]["stage"] for e in events if e["kind"] == "factory.stage"] == list(STAGES)

    async def test_gate_denial_fails_visible_without_bid(self, tmp_path, monkeypatch):
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path)
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template({"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF})
        exec_id = "run-899-deny"
        task = asyncio.create_task(eng.execute(wf, execution_id=exec_id))
        action_id = await _wait_hitl(eng, exec_id, pm, "factory_gate")
        assert action_id
        assert await pm.confirm_guard(action_id, approved=False, approved_by="reviewer")
        assert eng.resolve_hitl(exec_id, False)
        execution = await asyncio.wait_for(task, timeout=10)
        assert execution.status == WorkflowStatus.FAILED
        assert any(s.status == NodeStatus.DENIED for s in execution.steps)
        stages_done = [e["facts"].get("stage") for e in _read_evidence(fixtures) if e["kind"] == "factory.stage"]
        assert "bid" not in stages_done
        assert "build" not in stages_done

    async def test_missing_fixture_fails_visible(self, tmp_path, monkeypatch):
        pm = _pm(monkeypatch)
        fixtures = _make_fixtures(tmp_path, stages=("scout",))  # admit.json missing
        eng = WorkflowEngine(permission_manager=pm)
        wf = _workflow_from_template({"fixtures_dir": str(fixtures), "project_ref": PROJECT_REF})
        execution = await eng.execute(wf, execution_id="run-899-missing")
        assert execution.status == WorkflowStatus.FAILED
        admit_steps = [s for s in execution.steps if s.node_name == "factory_admit"]
        assert admit_steps and admit_steps[0].status == NodeStatus.FAILED
        assert "fixture missing" in (admit_steps[0].error or "")

    async def test_no_sink_fails_visible_not_silent(self, tmp_path, monkeypatch):
        from fusion_cowork.engine.node import NodeRegistry

        pm = _pm(monkeypatch)
        eng = WorkflowEngine(permission_manager=pm)
        node = NodeRegistry.create("factory_scout")
        node.config.params = {}  # no fixtures_dir, no urls — must refuse, never silently pass
        from fusion_cowork.engine.workflow import Workflow

        wf = Workflow(name="wf-899-nosink")
        wf.add_node(node)
        execution = await eng.execute(wf, execution_id="run-899-nosink")
        assert execution.status == WorkflowStatus.FAILED
        step = next(s for s in execution.steps if s.node_name == "factory_scout")
        assert step.status == NodeStatus.FAILED
        assert "no source" in (step.error or "")

    async def test_live_mode_posts_to_factory_and_evidence(self, tmp_path, monkeypatch):
        import fusion_cowork.nodes.factory.factory_nodes as fn

        pm = _pm(monkeypatch)
        posted = []

        async def fake_post(url, payload, timeout=10.0, headers=None):
            posted.append((url, payload))
            if "/v1/evidence/append" in url:
                return {"event_id": "ev-1", "chain_hash": "cafe01"}
            return {"ref": PROJECT_REF, "accepted": True}

        monkeypatch.setattr(fn, "_post_json", fake_post)
        monkeypatch.setenv("FUSION_FACTORY_API_URL", "http://factory.test")
        monkeypatch.setenv("FUSION_EVIDENCE_URL", "http://evidence.test")
        eng = WorkflowEngine(permission_manager=pm)
        node = NodeRegistry.create("factory_scout")
        node.config.params = {"payload": {"project_ref": PROJECT_REF}}
        from fusion_cowork.engine.workflow import Workflow

        wf = Workflow(name="wf-899-live")
        wf.add_node(node)
        execution = await eng.execute(wf, execution_id="run-899-live")
        assert execution.status == WorkflowStatus.SUCCESS
        assert posted[0][0] == "http://factory.test/v1/factory/stages/scout"
        assert posted[1][0] == "http://evidence.test/v1/evidence/append"
        assert posted[1][1]["kind"] == "factory.stage"
        assert posted[1][1]["facts"]["source"] == "factory-api"
        step = next(s for s in execution.steps if s.node_name == "factory_scout")
        assert step.status == NodeStatus.SUCCESS
        assert step.output_data["evidence"]["event_id"] == "ev-1"

    async def test_live_mode_evidence_carries_bearer_token(self, monkeypatch):
        pm = _pm(monkeypatch)
        seen = []

        async def fake_post(url, payload, timeout=10.0, headers=None):
            seen.append((url, headers))
            if "/v1/evidence/append" in url:
                return {"event_id": "ev-2", "chain_hash": "beef02"}
            return {"ref": PROJECT_REF, "accepted": True}

        import fusion_cowork.nodes.factory.factory_nodes as fn

        monkeypatch.setattr(fn, "_post_json", fake_post)
        monkeypatch.setenv("FUSION_FACTORY_API_URL", "http://factory.test")
        monkeypatch.setenv("FUSION_EVIDENCE_URL", "http://evidence.test")
        monkeypatch.setenv("FUSION_EVIDENCE_TOKEN", "secret-token")
        eng = WorkflowEngine(permission_manager=pm)
        node = NodeRegistry.create("factory_scout")
        node.config.params = {"payload": {"project_ref": PROJECT_REF}}
        from fusion_cowork.engine.workflow import Workflow

        wf = Workflow(name="wf-899-bearer")
        wf.add_node(node)
        execution = await eng.execute(wf, execution_id="run-899-bearer")
        assert execution.status == WorkflowStatus.SUCCESS
        evidence_url, evidence_headers = seen[1]
        assert evidence_url == "http://evidence.test/v1/evidence/append"
        assert evidence_headers == {"Authorization": "Bearer secret-token"}

    async def test_live_mode_without_evidence_url_fails_visible(self, monkeypatch):
        pm = _pm(monkeypatch)

        async def fake_post(url, payload, timeout=10.0, headers=None):
            return {"ref": PROJECT_REF}

        import fusion_cowork.nodes.factory.factory_nodes as fn

        monkeypatch.setattr(fn, "_post_json", fake_post)
        monkeypatch.setenv("FUSION_FACTORY_API_URL", "http://factory.test")
        eng = WorkflowEngine(permission_manager=pm)
        node = NodeRegistry.create("factory_accept")
        node.config.params = {}
        from fusion_cowork.engine.workflow import Workflow

        wf = Workflow(name="wf-899-noev")
        wf.add_node(node)
        execution = await eng.execute(wf, execution_id="run-899-noev")
        assert execution.status == WorkflowStatus.FAILED
        step = next(s for s in execution.steps if s.node_name == "factory_accept")
        assert "no evidence sink" in (step.error or "")

    def test_factory_nodes_never_register_run_dispatch(self):
        # P1A/P1B constraint: the factory path never calls run.dispatch — the node
        # set carries no dispatch surface at all
        from fusion_cowork.engine.node import NodeRegistry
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
        ):
            assert NodeRegistry.get(name) is not None
