# issue #798: DeckAST compiler node (office_deck) — cowork leg of the
# office-api /v1/decks/* contract. Offline: httpx ASGITransport stub of the
# deck endpoints; verifies compile strictness (error diagnostics fail visibly
# with actionable JSON paths), patch revision conflicts, artifact download,
# preview 503 honesty, and schema fetch.

from __future__ import annotations

import asyncio
import json

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from fusion_cowork.engine.node import NodeConfig, NodeRegistry, NodeStatus

_STUB_DECK_ID = "deck-1"


def _office_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/decks/schema")
    async def schema():
        return {
            "themes": ["exec_light", "tech_dark", "academic_clean"],
            "layouts": {"title": {"char_budget": 40}, "bullets": {"char_budget": 300}},
            "diagnostic_codes": ["E_RENDER_OVERLAP", "W_TEXT_OVER_BUDGET"],
        }

    @app.post("/v1/decks/compile")
    async def compile(body: dict):
        ast = body.get("ast") or {}
        if not ast.get("slides"):
            return JSONResponse(
                {
                    "diagnostics": [
                        {"code": "E_AST_EMPTY", "severity": "error", "path": "$.slides", "message": "no slides"}
                    ]
                },
                status_code=422,
            )
        diags = []
        if any(s.get("too_long") for s in ast["slides"]):
            diags.append(
                {"code": "W_TEXT_OVER_BUDGET", "severity": "warning", "path": "$.slides[0].bullets", "message": "long"}
            )
        if any(s.get("overlap") for s in ast["slides"]):
            diags.append(
                {
                    "code": "E_RENDER_OVERLAP",
                    "severity": "error",
                    "path": "$.slides[1]",
                    "message": "boxes overlap",
                }
            )
        if any(d["severity"] == "error" for d in diags):
            return JSONResponse({"diagnostics": diags}, status_code=422)
        return {
            "deck_id": _STUB_DECK_ID,
            "revision": 1,
            "artifact": {"path": "decks/deck-1.pptx", "size": 1234, "sha256": "abc"},
            "slide_manifest": [{"slide_id": "s1", "hash": "h1"}],
            "diagnostics": diags,
            "metrics": {"slides": len(ast["slides"])},
        }

    @app.patch("/v1/decks/{deck_id}/slides")
    async def patch_slides(deck_id: str, body: dict):
        if body.get("expected_revision") != 1:
            return JSONResponse({"code": "E_REVISION_MISMATCH", "manifest": {"revision": 3}}, status_code=409)
        ops = body.get("operations") or []
        if any(op.get("slide_id") == "missing" for op in ops):
            return JSONResponse({"code": "E_SLIDE_ID_NOT_FOUND"}, status_code=404)
        return {
            "deck_id": deck_id,
            "revision": 2,
            "slide_manifest": [{"slide_id": "s2", "hash": "h2"}],
            "diagnostics": [],
        }

    @app.get("/v1/decks/{deck_id}/artifact")
    async def artifact(deck_id: str):
        from fastapi import Response

        return Response(
            content=b"PK\x03\x04fake-pptx-bytes",
            media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )

    @app.post("/v1/decks/{deck_id}/preview")
    async def preview(deck_id: str, body: dict):
        return {"pages": [{"slide_id": "s1", "png_base64": "aGVsbG8="}]}

    return app


def _patch_transports(monkeypatch, app):
    import fusion_cowork.nodes.office.deck_nodes as dn

    real_async_client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("timeout", None)
        return real_async_client(transport=httpx.ASGITransport(app=app), base_url="http://stub")

    monkeypatch.setattr(
        dn, "loopback_async_client", factory
    )  # issue #921: deck nodes build clients via the loopback helper
    return dn


def _make(node_name, **params):
    return NodeRegistry.get(node_name)(f"n-{node_name}", NodeConfig(params=params))


def _run(node, inputs=None):
    return asyncio.run(node.execute(inputs or {}))


_AST = {"slides": [{"layout": "title", "title": "Q4 review"}]}


class TestRegistration:
    def test_node_registered_with_aliases(self):
        from fusion_cowork import NODE_NAME_ALIASES

        assert NodeRegistry.get("office_deck") is not None
        aliased = {k for k, v in NODE_NAME_ALIASES.items() if v == "office_deck"}
        assert "演示文稿编译" in aliased


class TestCompile:
    def test_compile_success_with_warnings(self, monkeypatch, tmp_path):
        _patch_transports(monkeypatch, _office_app())
        node = _make(
            "office_deck",
            op="compile",
            ast={"slides": [{"layout": "bullets", "too_long": True}]},
            strict_mode=False,
            rollout_id="r-798",
        )
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert result.data["deck_id"] == _STUB_DECK_ID
        assert result.data["revision"] == 1
        assert len(result.data["warnings"]) == 1
        assert result.data["diagnostics"][0]["code"] == "W_TEXT_OVER_BUDGET"

    def test_compile_error_diagnostics_fail_visibly(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make(
            "office_deck",
            op="compile",
            ast={"slides": [{"layout": "title"}, {"layout": "bullets", "overlap": True}]},
            strict_mode=False,
        )
        result = _run(node)
        assert result.status == NodeStatus.FAILED
        assert "E_RENDER_OVERLAP" in result.error
        assert "$.slides[1]" in result.error

    def test_compile_422_lists_actionable_paths(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="compile", ast={"slides": []})
        result = _run(node)
        assert result.status == NodeStatus.FAILED
        assert "E_AST_EMPTY" in result.error
        assert "$.slides" in result.error

    def test_compile_missing_ast_fails(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="compile")
        result = _run(node)
        assert result.status == NodeStatus.FAILED
        assert "ast" in result.error

    def test_compile_ast_json_string(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="compile", ast_json=json.dumps(_AST))
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS


class TestPatch:
    def test_patch_success(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make(
            "office_deck",
            op="patch",
            deck_id=_STUB_DECK_ID,
            expected_revision=1,
            operations=[{"op": "replace_slide", "slide_id": "s1"}],
        )
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert result.data["revision"] == 2

    def test_patch_revision_conflict_surfaces_live_manifest(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make(
            "office_deck",
            op="patch",
            deck_id=_STUB_DECK_ID,
            expected_revision=0,
            operations=[{"op": "replace_slide", "slide_id": "s1"}],
        )
        result = _run(node)
        assert result.status == NodeStatus.FAILED
        assert "revision" in result.error.lower()

    def test_patch_unknown_slide_404(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make(
            "office_deck",
            op="patch",
            deck_id=_STUB_DECK_ID,
            expected_revision=1,
            operations=[{"op": "replace_slide", "slide_id": "missing"}],
        )
        result = _run(node)
        assert result.status == NodeStatus.FAILED

    def test_patch_requires_operations(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="patch", deck_id=_STUB_DECK_ID, expected_revision=1)
        result = _run(node)
        assert result.status == NodeStatus.FAILED


class TestArtifactPreviewSchema:
    def test_artifact_download_saves_bytes(self, monkeypatch, tmp_path):
        _patch_transports(monkeypatch, _office_app())
        out = tmp_path / "out.pptx"
        node = _make("office_deck", op="artifact", deck_id=_STUB_DECK_ID, save_path=str(out))
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert out.read_bytes() == b"PK\x03\x04fake-pptx-bytes"
        assert result.data["sha256"]
        assert result.data["size"] == out.stat().st_size

    def test_preview_503_is_honest_failure(self, monkeypatch):
        wrapper = FastAPI()

        @wrapper.post("/v1/decks/{deck_id}/preview")
        async def preview503(deck_id: str, body: dict):
            return JSONResponse({"code": "E_RENDER_POOL_UNAVAILABLE"}, status_code=503)

        _patch_transports(monkeypatch, wrapper)
        node = _make("office_deck", op="preview", deck_id=_STUB_DECK_ID, slide_ids=["s1"])
        result = _run(node)
        assert result.status == NodeStatus.FAILED
        assert "render pool unavailable" in result.error

    def test_preview_saves_pngs(self, monkeypatch, tmp_path):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="preview", deck_id=_STUB_DECK_ID, save_dir=str(tmp_path))
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        saved = result.data["saved"]
        assert len(saved) == 1
        assert saved[0].endswith(".png")

    def test_schema_fetch(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="schema")
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert "exec_light" in result.data["schema"]["themes"]


class TestOpsGuard:
    def test_unknown_op_fails(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="transmogrify")
        result = _run(node)
        assert result.status == NodeStatus.FAILED

    def test_patch_requires_deck_id(self, monkeypatch):
        _patch_transports(monkeypatch, _office_app())
        node = _make("office_deck", op="patch", operations=[{"op": "replace_slide", "slide_id": "s1"}])
        result = _run(node)
        assert result.status == NodeStatus.FAILED
