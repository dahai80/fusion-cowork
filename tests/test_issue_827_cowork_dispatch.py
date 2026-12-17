# issue #827: generic cowork.dispatch — workflow registry (builtin templates),
# dispatch surface with trace_context passthrough, run status, fail-visible errors.

from __future__ import annotations

import pytest

FIRST_BATCH = {"office_research_deck", "multi_step_research", "agent_team_dispatch"}


def test_builtin_registry_contains_first_batch():
    from fusion_cowork.templates.template_manager import TemplateManager

    ids = {t["id"] for t in TemplateManager().list_templates()}
    assert ids >= FIRST_BATCH


def test_multi_step_research_assembles_valid_workflow():
    from fusion_cowork.templates.template_manager import TemplateManager

    wf = TemplateManager().template_to_workflow("multi_step_research", {"query": "fusion mlx", "max_results": 5})
    assert wf is not None
    assert wf.validate() == []
    assert set(wf.nodes.keys()) == {"search", "page", "notes"}
    edge = next(e for e in wf.edges if e.source_id == "page" and e.target_id == "notes")
    assert edge.source_output == "content"
    assert edge.target_input == "data"


def test_agent_team_dispatch_assembles_valid_workflow():
    from fusion_cowork.templates.template_manager import TemplateManager

    wf = TemplateManager().template_to_workflow(
        "agent_team_dispatch",
        {
            "team": "research",
            "member": "lead",
            "task_title": "T",
            "task_desc": "D",
            "brief": "B",
            "mode": "run",
            "trace_context": {"work_item_id": "wi-1", "dispatch_id": "d-1", "brain_mode": "fast"},
        },
    )
    assert wf is not None
    assert wf.validate() == []
    assert len(wf.nodes) == 1
    node = next(iter(wf.nodes.values()))
    assert node.name == "team_call"
    assert node.config.params["trace_context"] == {
        "work_item_id": "wi-1",
        "dispatch_id": "d-1",
        "brain_mode": "fast",
    }


@pytest.mark.asyncio
async def test_multi_step_research_run_empty_search_fails_visible(monkeypatch, tmp_path):
    from fusion_cowork.engine.node import NodeResult, NodeStatus
    from fusion_cowork.engine.workflow import WorkflowEngine, WorkflowStatus
    from fusion_cowork.nodes.tools.tool_nodes import WebSearchNode
    from fusion_cowork.templates.template_manager import TemplateManager

    async def _empty(self, inputs):
        return NodeResult(status=NodeStatus.SUCCESS, data={"results": [], "result_count": 0}, summary="no results")

    monkeypatch.setattr(WebSearchNode, "execute", _empty)
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "0")
    monkeypatch.chdir(tmp_path)

    wf = TemplateManager().template_to_workflow("multi_step_research", {"query": "q", "max_results": 5})
    execution = await WorkflowEngine().execute(wf)
    assert execution.status != WorkflowStatus.SUCCESS
    page_step = next(s for s in execution.steps if s.node_id == "page")
    assert page_step.status == NodeStatus.FAILED
    assert page_step.error
