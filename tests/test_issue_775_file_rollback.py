"""issue #775: file-effect journal + run rollback for the default local backend.

Covers: overwrite restore (backup), create removal (hash-guarded), created-file
edited-after-run skip, reverse-order restore across nodes, no-op outside an
engine run, engine-run integration (run_ids_var plumbing), and the
no-effects rollback report."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from fusion_cowork.engine.node import BaseNode, NodeRegistry, NodeResult, NodeStatus, register_node
from fusion_cowork.engine.rollback import (
    FileEffectJournal,
    mark_created,
    rollback_execution,
    run_ids_var,
    snapshot_before,
)
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine, WorkflowStatus

_WRITER_TARGET: Path = Path("/nonexistent-775")
_WRITER_CONTENT = "x"


@contextmanager
def _run_ctx(exec_id: str, node_id: str = "n1"):
    token = run_ids_var.set((exec_id, node_id))
    try:
        yield
    finally:
        run_ids_var.reset(token)


@register_node
class _JournalWriterNode(BaseNode):
    name = "_journal_writer_775"
    display_name = "Journal Writer 775"
    # i18n: user-facing
    description = "测试用: 写文件并记账副作用 (#775)"

    async def execute(self, inputs):
        from fusion_cowork.engine.rollback import mark_created, snapshot_before

        p = Path(_WRITER_TARGET)
        existed = p.exists()
        snapshot_before(p, op="write")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_WRITER_CONTENT, encoding="utf-8")
        if not existed:
            mark_created(p)
        return NodeResult(status=NodeStatus.SUCCESS, data={"path": str(p)}, summary="written")


@pytest.fixture
def journal(tmp_path):
    j = FileEffectJournal(tmp_path / "journal.db")
    yield j
    j.close()


def test_overwrite_rollback_restores_original(tmp_path, journal):
    f = tmp_path / "doc.txt"
    f.write_text("v1", encoding="utf-8")
    with _run_ctx("exec-ov"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("v2", encoding="utf-8")
    assert f.read_text(encoding="utf-8") == "v2"
    report = rollback_execution("exec-ov", journal)
    assert f.read_text(encoding="utf-8") == "v1"
    assert report.restored == [str(f)]
    assert report.errors == []


def test_create_rollback_removes_created_file(tmp_path, journal):
    f = tmp_path / "new.txt"
    with _run_ctx("exec-cr"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("created", encoding="utf-8")
        mark_created(f, journal=journal)
    report = rollback_execution("exec-cr", journal)
    assert not f.exists()
    assert report.removed == [str(f)]


def test_create_rollback_skips_user_edited_file(tmp_path, journal):
    f = tmp_path / "new.txt"
    with _run_ctx("exec-cr2"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("created", encoding="utf-8")
        mark_created(f, journal=journal)
    # user edits the file after the run — rollback must not clobber it
    f.write_text("user edit", encoding="utf-8")
    report = rollback_execution("exec-cr2", journal)
    assert f.read_text(encoding="utf-8") == "user edit"
    assert report.removed == []
    assert len(report.skipped) == 1


def test_reverse_order_restore_across_nodes(tmp_path, journal):
    # two nodes overwrite the same path; rollback restores the OLDEST state
    f = tmp_path / "doc.txt"
    f.write_text("orig", encoding="utf-8")
    with _run_ctx("exec-multi", node_id="n1"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("n1", encoding="utf-8")
    with _run_ctx("exec-multi", node_id="n2"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("n2", encoding="utf-8")
    rollback_execution("exec-multi", journal)
    assert f.read_text(encoding="utf-8") == "orig"


def test_no_engine_context_is_noop(tmp_path, journal):
    f = tmp_path / "doc.txt"
    assert snapshot_before(f, op="write", journal=journal) is None
    mark_created(f, journal=journal)
    assert journal.effects("any") == []


def test_journal_cleared_after_rollback(tmp_path, journal):
    f = tmp_path / "doc.txt"
    f.write_text("v1", encoding="utf-8")
    with _run_ctx("exec-clear"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("v2", encoding="utf-8")
    rollback_execution("exec-clear", journal)
    assert journal.effects("exec-clear") == []
    # second rollback is honestly empty
    report2 = rollback_execution("exec-clear", journal)
    assert report2.restored == [] and report2.removed == []


def test_missing_backup_reported_skipped(tmp_path, journal):
    f = tmp_path / "doc.txt"
    f.write_text("v1", encoding="utf-8")
    with _run_ctx("exec-nobackup"):
        snapshot_before(f, op="write", journal=journal)
        f.write_text("v2", encoding="utf-8")
    # simulate backup loss
    for eff in journal.effects("exec-nobackup"):
        Path(eff["backup_path"]).unlink(missing_ok=True)
    report = rollback_execution("exec-nobackup", journal)
    assert report.restored == []
    assert len(report.skipped) == 1 and report.skipped[0]["reason"] == "no backup available"


async def test_engine_run_journals_and_rolls_back(tmp_path, monkeypatch):
    global _WRITER_TARGET, _WRITER_CONTENT
    # the node journals through the process-wide singleton — point it at tmp
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "web"))
    monkeypatch.setattr("fusion_cowork.engine.rollback._journal", None)
    from fusion_cowork.engine.rollback import get_file_effect_journal

    NodeRegistry.register(_JournalWriterNode)
    f = tmp_path / "engine_out.txt"
    _WRITER_TARGET = f
    _WRITER_CONTENT = "engine"

    wf = Workflow(name="wf-775")  # i18n: user-facing
    wf.add_node(_JournalWriterNode(node_id="n1"))
    engine = WorkflowEngine()
    execution = await engine.execute(wf)
    assert execution.status == WorkflowStatus.SUCCESS
    assert f.read_text(encoding="utf-8") == "engine"

    journal = get_file_effect_journal()
    effects = journal.effects(execution.id)
    assert len(effects) == 1
    assert effects[0]["node_id"] == "n1"
    assert effects[0]["before_hash"] == ""  # file did not exist before the run

    report = rollback_execution(execution.id, journal)
    assert report.removed == [str(f)]
    assert not f.exists()


async def test_engine_overwrite_run_restores(tmp_path, monkeypatch):
    global _WRITER_TARGET, _WRITER_CONTENT
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "web"))
    monkeypatch.setattr("fusion_cowork.engine.rollback._journal", None)
    from fusion_cowork.engine.rollback import get_file_effect_journal

    NodeRegistry.register(_JournalWriterNode)
    f = tmp_path / "engine_ov.txt"
    f.write_text("before", encoding="utf-8")
    _WRITER_TARGET = f
    _WRITER_CONTENT = "after"

    wf = Workflow(name="wf-775-ov")  # i18n: user-facing
    wf.add_node(_JournalWriterNode(node_id="n1"))
    engine = WorkflowEngine()
    execution = await engine.execute(wf)
    assert execution.status == WorkflowStatus.SUCCESS

    journal = get_file_effect_journal()
    effects = journal.effects(execution.id)
    assert effects[0]["before_hash"] != ""
    rollback_execution(execution.id, journal)
    assert f.read_text(encoding="utf-8") == "before"


def test_rollback_report_shape(tmp_path, journal):
    report = rollback_execution("exec-empty", journal)
    d = report.to_dict()
    assert d == {
        "execution_id": "exec-empty",
        "restored": [],
        "removed": [],
        "skipped": [],
        "errors": [],
    }


# ── web route wiring (issue #775) ──

_STATIC_KEY = "test-key-775"


class TestRollbackRoute:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        from fusion_cowork.server import web_api

        monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", _STATIC_KEY)
        monkeypatch.setattr(web_api, "_module_key", lambda: "")
        monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
        monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "web"))
        monkeypatch.setattr("fusion_cowork.engine.rollback._journal", None)
        app = web_api.create_web_app(
            dist_dir=tmp_path / "no-dist",
            store_root=tmp_path / "workflows",
            space_data_dir=tmp_path / "spaces",
        )
        return TestClient(app)

    def _auth(self):
        return {"Authorization": f"Bearer {_STATIC_KEY}"}

    def test_rollback_no_effects_404(self, client):
        resp = client.post("/api/runs/exec-unknown-775/rollback", headers=self._auth())
        assert resp.status_code == 404
        assert resp.json()["detail"]["code"] == "no_effects"

    def test_rollback_unauthorized(self, client):
        resp = client.post("/api/runs/exec-x/rollback")
        assert resp.status_code in (401, 403)

    def test_rollback_success_returns_report(self, client, tmp_path):
        from fusion_cowork.engine.rollback import get_file_effect_journal, run_ids_var

        f = tmp_path / "route_out.txt"
        f.write_text("v1", encoding="utf-8")
        journal = get_file_effect_journal()
        token = run_ids_var.set(("exec-route-775", "n1"))
        try:
            snapshot_before(f, op="write", journal=journal)
        finally:
            run_ids_var.reset(token)
        f.write_text("v2", encoding="utf-8")

        resp = client.post("/api/runs/exec-route-775/rollback", headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["restored"] == [str(f)]
        assert f.read_text(encoding="utf-8") == "v1"
