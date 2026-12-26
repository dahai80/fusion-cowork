# issue #798: DeckAST deterministic compiler node family — cowork side of the
# cross-repo contract (architecture/intelligent-office-20260-1214.md). Calls
# fusion-office office-api /v1/decks/* (DeckAST v1: semantic layouts only, no
# coordinates; the renderer owns geometry). Diagnostics are deterministic and
# actionable per JSON path, so compile failures surface them for the workflow
# loop to fix via the patch op instead of delivering compiled_with_errors
# artifacts. Upstream service — this file only calls it.

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

from fusion_cowork._loopback_http import loopback_async_client
from fusion_cowork.deck_pipeline.adapters.office_http import _caller_identity_header
from fusion_cowork.engine.node import NodeResult, NodeStatus, register_node

from .office_nodes import (
    OfficeBaseNode,
    _office_base,
    _read_file,
    _write_output,
)

logger = logging.getLogger(__name__)

_DECK_TIMEOUT = 120.0


def _deck_headers() -> Dict[str, str]:
    caller = _caller_identity_header()
    return {"X-Fusion-Caller": caller} if caller else {}


def _parse_ast(params: Dict[str, Any]) -> Dict[str, Any]:
    ast = params.get("ast")
    if isinstance(ast, dict) and ast:
        return ast
    ast_json = str(params.get("ast_json") or "")
    if ast_json.strip():
        return json.loads(ast_json)
    ast_path = str(params.get("ast_path") or "")
    if ast_path:
        return json.loads(_read_file(ast_path).decode("utf-8"))
    raise ValueError("one of ast, ast_json or ast_path is required")


def _error_diagnostics(diagnostics: List[Any]) -> List[Dict[str, Any]]:
    # defensive on shape: severity=="error" or an E_* diagnostic code both count
    errors = []
    for d in diagnostics or []:
        if not isinstance(d, dict):
            continue
        severity = str(d.get("severity") or "")
        code = str(d.get("code") or "")
        if severity == "error" or code.startswith("E_"):
            errors.append(d)
    return errors


def _describe_diagnostic(d: Dict[str, Any]) -> str:
    path = d.get("path") or d.get("json_path") or "?"
    return f"{d.get('code', 'E_UNKNOWN')} at {path}: {d.get('message', '')}".strip()


@register_node
class OfficeDeckNode(OfficeBaseNode):
    # office.deck — DeckAST compile/patch/artifact/preview/schema ops against
    # office-api /v1/decks/*. Compile defaults to strict_mode (recommended for
    # automated pipelines); error diagnostics fail the node visibly with the
    # actionable JSON paths so the workflow loop can patch flagged slides.
    name = "office_deck"
    display_name = "演示文稿编译"  # i18n: user-facing
    description = "DeckAST deterministic compile via office-api /v1/decks/* (compile, patch, artifact, preview, schema)"
    icon = "deck"
    default_label = "演示文稿编译"  # i18n: user-facing

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["compile", "patch", "artifact", "preview", "schema"],
                    "default": "compile",
                },
                "ast": {"type": "object", "description": "DeckAST payload (inline object)"},
                "ast_json": {"type": "string", "description": "DeckAST payload as JSON string"},
                "ast_path": {"type": "string", "description": "DeckAST payload JSON file path"},
                "strict_mode": {"type": "boolean", "default": True},
                "auto_shrink_font": {"type": "boolean", "default": False},
                "min_font_pt": {"type": "number", "default": 0},
                "deck_id": {"type": "string", "description": "deck id (patch/artifact/preview)"},
                "expected_revision": {"type": "integer", "description": "optimistic concurrency (patch)"},
                "operations": {
                    "type": "array",
                    "description": "patch ops (replace_slide/delete_slide/insert_after/insert_before/move_slide)",
                },
                "slide_ids": {"type": "array", "description": "slide ids to preview (empty = all)"},
                "save_path": {"type": "string", "description": "artifact output path"},
                "save_dir": {"type": "string", "description": "preview PNG output directory"},
                "office_api_url": {"type": "string", "default": ""},
                "rollout_id": {"type": "string", "default": ""},
            },
            "required": ["op"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        op = str(params.get("op") or "compile").lower()
        try:
            if op == "compile":
                return await self._op_compile(params)
            if op == "patch":
                return await self._op_patch(params)
            if op == "artifact":
                return await self._op_artifact(params)
            if op == "preview":
                return await self._op_preview(params)
            if op == "schema":
                return await self._op_schema(params)
            return await self._fail(params, f"unknown op: {op}", "unknown deck op")
        except ValueError as e:
            return await self._fail(params, str(e), "deck input error")
        except Exception as e:
            return await self._fail(params, str(e), "deck compile error")

    async def _op_compile(self, params: Dict[str, Any]) -> NodeResult:
        ast = _parse_ast(params)
        options: Dict[str, Any] = {"strict_mode": bool(params.get("strict_mode", True))}
        if params.get("auto_shrink_font"):
            options["auto_shrink_font"] = True
        if params.get("min_font_pt"):
            options["min_font_pt"] = params.get("min_font_pt")
        async with loopback_async_client(timeout=_DECK_TIMEOUT) as client:
            resp = await client.post(
                f"{_office_base(params)}/v1/decks/compile",
                json={"ast": ast, "options": options},
                headers=_deck_headers(),
            )
        if resp.status_code == 422:
            body = resp.json() if "json" in resp.headers.get("content-type", "") else {}
            diags = body.get("diagnostics") or []
            listed = "; ".join(_describe_diagnostic(d) for d in _error_diagnostics(diags)) or resp.text[:300]
            return await self._fail(params, f"office-api deck compile rejected: {listed}", "deck compile rejected")
        if resp.status_code != 200:
            return await self._fail(
                params, f"office-api decks/compile {resp.status_code}: {resp.text[:300]}", "deck compile failed"
            )
        body = resp.json()
        errors = _error_diagnostics(body.get("diagnostics"))
        if errors:
            # strict or not: error diagnostics mean the artifact is not
            # deliverable — fail visibly with the actionable JSON paths
            listed = "; ".join(_describe_diagnostic(d) for d in errors)
            return await self._fail(
                params,
                f"deck compile produced error diagnostics: {listed}",
                "deck has error diagnostics",
            )
        warnings = [d for d in body.get("diagnostics") or [] if isinstance(d, dict) and d not in errors]
        deck_id = str(body.get("deck_id") or "")
        artifact = body.get("artifact") or {}
        summary = f"compiled deck {deck_id} rev {body.get('revision')} ({artifact.get('size', 0)} bytes)"
        if warnings:
            summary += f", {len(warnings)} warning(s)"
        result = NodeResult(
            status=NodeStatus.SUCCESS,
            data={
                "deck_id": deck_id,
                "revision": body.get("revision"),
                "artifact": artifact,
                "slide_manifest": body.get("slide_manifest"),
                "diagnostics": body.get("diagnostics") or [],
                "metrics": body.get("metrics") or {},
                "warnings": warnings,
            },
            summary=summary,
        )
        return await self._finish(params, result)

    async def _op_patch(self, params: Dict[str, Any]) -> NodeResult:
        deck_id = str(params.get("deck_id") or "")
        operations = params.get("operations")
        if not deck_id:
            return await self._fail(params, "deck_id is required", "missing deck_id")
        if not isinstance(operations, list) or not operations:
            return await self._fail(params, "operations must be a non-empty list", "missing patch operations")
        async with loopback_async_client(timeout=_DECK_TIMEOUT) as client:
            resp = await client.patch(
                f"{_office_base(params)}/v1/decks/{deck_id}/slides",
                json={"expected_revision": params.get("expected_revision"), "operations": operations},
                headers=_deck_headers(),
            )
        if resp.status_code == 409:
            body = resp.json() if "json" in resp.headers.get("content-type", "") else {}
            live = body.get("manifest") or body.get("live_manifest") or body
            return await self._fail(
                params,
                f"revision mismatch on deck {deck_id}: live revision is {live.get('revision')} (manifest attached to output)",
                "deck revision conflict",
            )
        if resp.status_code == 404:
            return await self._fail(params, f"slide id not found on deck {deck_id}", "deck slide not found")
        if resp.status_code != 200:
            return await self._fail(
                params, f"office-api decks patch {resp.status_code}: {resp.text[:300]}", "deck patch failed"
            )
        body = resp.json()
        errors = _error_diagnostics(body.get("diagnostics"))
        if errors:
            listed = "; ".join(_describe_diagnostic(d) for d in errors)
            return await self._fail(
                params, f"deck patch produced error diagnostics: {listed}", "deck has error diagnostics"
            )
        result = NodeResult(
            status=NodeStatus.SUCCESS,
            data={
                "deck_id": deck_id,
                "revision": body.get("revision"),
                "slide_manifest": body.get("slide_manifest"),
                "diagnostics": body.get("diagnostics") or [],
            },
            summary=f"patched deck {deck_id} to revision {body.get('revision')}",
        )
        return await self._finish(params, result)

    async def _op_artifact(self, params: Dict[str, Any]) -> NodeResult:
        deck_id = str(params.get("deck_id") or "")
        if not deck_id:
            return await self._fail(params, "deck_id is required", "missing deck_id")
        async with loopback_async_client(timeout=_DECK_TIMEOUT) as client:
            resp = await client.get(f"{_office_base(params)}/v1/decks/{deck_id}/artifact", headers=_deck_headers())
        if resp.status_code != 200:
            return await self._fail(
                params, f"office-api decks artifact {resp.status_code}: {resp.text[:300]}", "artifact download failed"
            )
        save_path = _write_output(str(params.get("save_path") or ""), resp.content, f"{deck_id}.pptx")
        sha256 = hashlib.sha256(resp.content).hexdigest()
        result = NodeResult(
            status=NodeStatus.SUCCESS,
            data={"deck_id": deck_id, "save_path": save_path, "size": len(resp.content), "sha256": sha256},
            summary=f"deck {deck_id} artifact saved to {save_path} ({len(resp.content)} bytes)",
        )
        return await self._finish(params, result)

    async def _op_preview(self, params: Dict[str, Any]) -> NodeResult:
        deck_id = str(params.get("deck_id") or "")
        if not deck_id:
            return await self._fail(params, "deck_id is required", "missing deck_id")
        slide_ids = params.get("slide_ids") if isinstance(params.get("slide_ids"), list) else []
        async with loopback_async_client(timeout=_DECK_TIMEOUT) as client:
            resp = await client.post(
                f"{_office_base(params)}/v1/decks/{deck_id}/preview",
                json={"slide_ids": slide_ids},
                headers=_deck_headers(),
            )
        if resp.status_code == 503:
            return await self._fail(
                params, "render pool unavailable on this host (LibreOffice/pdftoppm missing)", "preview unavailable"
            )
        if resp.status_code != 200:
            return await self._fail(
                params, f"office-api decks preview {resp.status_code}: {resp.text[:300]}", "preview render failed"
            )
        body = resp.json()
        pages = body.get("pages") or body.get("images") or []
        save_dir = Path(str(params.get("save_dir") or "")).expanduser() if params.get("save_dir") else None
        saved: List[str] = []
        if save_dir is not None:
            save_dir.mkdir(parents=True, exist_ok=True)
            for i, page in enumerate(pages):
                b64 = page.get("png_base64") or page.get("data") or ""
                if not b64:
                    continue
                import base64

                out = save_dir / f"{deck_id}-{page.get('slide_id') or i}.png"
                out.write_bytes(base64.b64decode(b64))
                saved.append(str(out))
        result = NodeResult(
            status=NodeStatus.SUCCESS,
            data={"deck_id": deck_id, "pages": pages, "saved": saved},
            summary=f"rendered {len(pages)} preview page(s) for deck {deck_id}",
        )
        return await self._finish(params, result)

    async def _op_schema(self, params: Dict[str, Any]) -> NodeResult:
        async with loopback_async_client(timeout=_DECK_TIMEOUT) as client:
            resp = await client.get(f"{_office_base(params)}/v1/decks/schema", headers=_deck_headers())
        if resp.status_code != 200:
            return await self._fail(
                params, f"office-api decks schema {resp.status_code}: {resp.text[:300]}", "schema fetch failed"
            )
        body = resp.json()
        result = NodeResult(
            status=NodeStatus.SUCCESS,
            data={"schema": body},
            summary="fetched DeckAST compiler schema (themes, budgets, diagnostic codes)",
        )
        return await self._finish(params, result)
