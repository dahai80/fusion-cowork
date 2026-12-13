"""issue #776: per-run workspace directory — file-centric run context.

Covers: engine workspace creation + ContextVar plumbing, opt-out env,
file_output workspace default (explicit path wins), safe_resolve
anti-traversal, listing + text preview, retention cleanup, and the web
Files routes (404 / listing / traversal 400 / content)."""

from __future__ import annotations

import os
import time

import pytest

from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, WorkflowStatus
from fusion_cowork.engine.workspace import (
    cleanup_expired_workspaces,
    current_workspace,
    list_workspace_files,
    read_workspace_file,
    safe_resolve,
)
from fusion_cowork.nodes.io.file_io import FileOutputNode


@register_node
class _WsProbeNode(BaseNode):
    name = "_ws_probe_776"
    display_name = "Workspace Probe 776"
    # i18n: user-facing
    description = "测试用: 记录执行时的工作区上下文"

    async def execute(self, inputs):
        ws = current_workspace()
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={"workspace": str(ws) if ws else ""},
            summary="ok",
        )


@pytest.fixture
def ws_base(tmp_path, monkeypatch):
    # workspace tests exercise default-ON: unpin the conftest FUSION_COWORK_RUN_WORKSPACE=0 pin
    monkeypatch.delenv("FUSION_COWORK_RUN_WORKSPACE", raising=False)
    monkeypatch.setenv("FUSION_COWORK_WORKSPACE_DIR", str(tmp_path / "workspaces"))
    return tmp_path / "workspaces"


async def test_engine_creates_workspace_and_exposes_context(ws_base):
    NodeRegistry.register(_WsProbeNode)
    wf = Workflow(name="wf-776")  # i18n: user-facing
    wf.add_node(_WsProbeNode(node_id="n1"))
    engine = WorkflowEngine()
    execution = await engine.execute(wf)
    assert execution.status == WorkflowStatus.SUCCESS

    ws_dir = ws_base / execution.id
    assert ws_dir.is_dir()
    probe = execution.steps[0].output_data or {}
    assert probe.get("workspace") == str(ws_dir)


async def test_engine_workspace_opt_out(ws_base, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_RUN_WORKSPACE", "0")
    NodeRegistry.register(_WsProbeNode)
    wf = Workflow(name="wf-776-off")  # i18n: user-facing
    wf.add_node(_WsProbeNode(node_id="n1"))
    engine = WorkflowEngine()
    execution = await engine.execute(wf)
    assert execution.status == WorkflowStatus.SUCCESS
    probe = execution.steps[0].output_data or {}
    assert probe.get("workspace") == ""
    assert not (ws_base / execution.id).exists()


async def test_file_output_defaults_into_workspace(ws_base):
    wf = Workflow(name="wf-776-fo")  # i18n: user-facing
    wf.add_node(FileOutputNode(node_id="n1"))
    engine = WorkflowEngine()
    execution = await engine.execute(wf, initial_input={"data": {"k": "v"}})
    assert execution.status == WorkflowStatus.SUCCESS

    ws_dir = ws_base / execution.id
    files = list(ws_dir.glob("report_*"))
    assert files, f"expected file_output inside workspace {ws_dir}"


async def test_file_output_explicit_path_wins(ws_base, tmp_path):
    explicit = tmp_path / "explicit_out"
    wf = Workflow(name="wf-776-fo2")  # i18n: user-facing
    wf.add_node(FileOutputNode(node_id="n1", config=None))
    engine = WorkflowEngine()
    # params route: construct the node with explicit config
    from fusion_cowork.engine.node import NodeConfig

    wf.nodes["n1"] = FileOutputNode(node_id="n1", config=NodeConfig(params={"output_path": str(explicit)}))
    execution = await engine.execute(wf, initial_input={"data": {"k": "v"}})
    assert execution.status == WorkflowStatus.SUCCESS
    assert any(explicit.glob("report_*"))


def test_safe_resolve_blocks_traversal(ws_base, tmp_path):
    os.makedirs(ws_base / "exec-t", exist_ok=True)
    root = safe_resolve("exec-t")
    assert root == (ws_base / "exec-t").resolve()
    with pytest.raises(ValueError):
        safe_resolve("exec-t", "../outside.txt")
    with pytest.raises(ValueError):
        safe_resolve("exec-t", "/etc/passwd")
    # nested-but-inside is fine
    (ws_base / "exec-t" / "sub").mkdir()
    assert safe_resolve("exec-t", "sub").is_dir()


def test_list_and_read_workspace_files(ws_base):
    d = ws_base / "exec-ls"
    (d / "sub").mkdir(parents=True)
    (d / "b.txt").write_text("hello 776", encoding="utf-8")
    (d / "sub" / "c.bin").write_bytes(b"\x00\x01")

    listing = list_workspace_files("exec-ls")
    names = [e["name"] for e in listing["entries"]]
    assert names == ["sub", "b.txt"]  # dirs first, then files
    assert listing["entries"][1]["size"] == len("hello 776")

    sub = list_workspace_files("exec-ls", "sub")
    assert [e["name"] for e in sub["entries"]] == ["c.bin"]

    content = read_workspace_file("exec-ls", "b.txt")
    assert content["content"] == "hello 776"
    assert content["truncated"] is False

    with pytest.raises(ValueError):
        read_workspace_file("exec-ls", "sub/c.bin")  # binary refused honestly
    with pytest.raises(FileNotFoundError):
        list_workspace_files("exec-missing")


def test_cleanup_expired_workspaces(ws_base):
    base = ws_base
    old = base / "exec-old"
    new = base / "exec-new"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    (old / "f.txt").write_text("x", encoding="utf-8")
    aged = time.time() - 30 * 86400
    os.utime(old, (aged, aged))

    removed = cleanup_expired_workspaces(retention_days=7)
    assert removed == ["exec-old"]
    assert not old.exists()
    assert new.exists()


# ── web routes ──

_STATIC_KEY = "test-key-776"


class TestWorkspaceRoutes:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from fusion_cowork.server import web_api

        monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", _STATIC_KEY)
        monkeypatch.setattr(web_api, "_module_key", lambda: "")
        monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
        monkeypatch.setenv("FUSION_COWORK_WORKSPACE_DIR", str(tmp_path / "workspaces"))
        app = web_api.create_web_app(
            dist_dir=tmp_path / "no-dist",
            store_root=tmp_path / "workflows",
            space_data_dir=tmp_path / "spaces",
        )
        return TestClient(app)

    def _auth(self):
        return {"Authorization": f"Bearer {_STATIC_KEY}"}

    def test_files_no_workspace_404(self, client):
        resp = client.get("/api/runs/exec-none-776/files", headers=self._auth())
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "no_workspace"

    def test_files_listing_and_traversal_400(self, client, tmp_path):
        d = tmp_path / "workspaces" / "exec-ws-776"
        d.mkdir(parents=True)
        (d / "out.txt").write_text("x", encoding="utf-8")

        resp = client.get("/api/runs/exec-ws-776/files", headers=self._auth())
        assert resp.status_code == 200
        assert [e["name"] for e in resp.json()["entries"]] == ["out.txt"]

        bad = client.get("/api/runs/exec-ws-776/files", params={"path": "../.."}, headers=self._auth())
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "bad_path"

    def test_file_content_route(self, client, tmp_path):
        d = tmp_path / "workspaces" / "exec-ws-c"
        d.mkdir(parents=True)
        (d / "log.txt").write_text("line-1", encoding="utf-8")

        resp = client.get("/api/runs/exec-ws-c/files/content", params={"path": "log.txt"}, headers=self._auth())
        assert resp.status_code == 200
        assert resp.json()["content"] == "line-1"

        missing = client.get("/api/runs/exec-ws-c/files/content", params={"path": "nope.txt"}, headers=self._auth())
        assert missing.status_code == 404

        noparam = client.get("/api/runs/exec-ws-c/files/content", headers=self._auth())
        assert noparam.status_code == 400
