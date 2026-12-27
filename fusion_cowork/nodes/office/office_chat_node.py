# issue fusion-site#268: conversational office agent node. The primary office
# chat must run on the cowork control plane with model-selected server-side
# tools calling the real fusion-office document APIs — the site must not own
# classification, retrieval, or document prompting. This node runs a bounded
# OpenAI-style tool loop on the shared FusionMLXClient: the model picks
# docx/pptx/xlsx operations, the node executes them against office-api
# (:11492), feeds results back, and returns the final reply plus a full tool
# trace. Host paths never leave the node except inside tool_trace summaries
# consumed by server-side run state, not by browsers.

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List

import httpx

from fusion_cowork._loopback_http import loopback_async_client
from fusion_cowork.ai.mlx_client import FusionMLXClient
from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus, register_node
from fusion_cowork.nodes.office.office_nodes import _office_base, _read_file, _write_output

logger = logging.getLogger(__name__)

_DEFAULT_MAX_TURNS = 6
_MAX_TOOL_RESULT_CHARS = 4000

# Model-facing tool surface: one tool per real office-api operation. The
# descriptions are the model's contract — they carry the draft-then-finalize
# discipline the old site-side system prompt used to own.
TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_document",
            "description": (
                "Create a real .docx file from markdown. Use markdown headings "
                "(#, ##, ###) and pipe tables. Call this when the user asks for a "
                "document and the draft text is settled, or to persist a draft you "
                "also show in your reply."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "markdown": {"type": "string", "description": "markdown source of the document"},
                    "output_path": {"type": "string", "description": "optional absolute save path"},
                },
                "required": ["markdown"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fill_document",
            "description": "Fill placeholders ({{name}}) in an existing .docx template with values. Modifies only the placeholders; unrelated content is preserved by office-api.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "path of the existing docx"},
                    "values": {"type": "object", "description": "placeholder name -> replacement text"},
                },
                "required": ["file_path", "values"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "parse_document",
            "description": "Read an existing .docx and return its content blocks. Use it to inspect a document before modifying it, or to verify a change.",
            "parameters": {
                "type": "object",
                "properties": {"file_path": {"type": "string", "description": "path of the docx to read"}},
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_slides",
            "description": 'Create a real .pptx file. Input is JSON: [{"title": str, "lines": [str]}]. Call it when the user approves a deck draft you have shown.',
            "parameters": {
                "type": "object",
                "properties": {
                    "slides": {"type": "string", "description": "JSON array of {title, lines[]}"},
                    "output_path": {"type": "string", "description": "optional absolute save path"},
                },
                "required": ["slides"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "parse_slides",
            "description": "Read an existing .pptx and return its slides. Use it to inspect or verify a deck.",
            "parameters": {
                "type": "object",
                "properties": {"file_path": {"type": "string", "description": "path of the pptx to read"}},
                "required": ["file_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "parse_spreadsheet",
            "description": "Read an existing .xlsx and return sheet rows. Use it to inspect table data before writing a report or updating the sheet.",
            "parameters": {
                "type": "object",
                "properties": {"file_path": {"type": "string", "description": "path of the xlsx to read"}},
                "required": ["file_path"],
            },
        },
    },
]


def _parse_messages(messages_json: str) -> List[Dict[str, str]]:
    raw = json.loads(messages_json)
    if not isinstance(raw, list):
        raise ValueError("messages_json must be a JSON array")
    out: List[Dict[str, str]] = []
    for m in raw:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        if role in ("user", "assistant") and content:
            out.append({"role": role, "content": content[:60000]})
    if not out or out[-1]["role"] != "user":
        raise ValueError("messages must end with a user turn")
    return out


def _system_prompt(locale: str) -> str:
    lang = "Chinese" if locale == "zh" else "English"
    return (
        "You are the Fusion Office assistant running on the cowork control plane "
        "with server-side tools that operate on REAL documents via fusion-office. "
        "Tool discipline: inspect before modifying (parse_document / parse_slides / "
        "parse_spreadsheet); show the concrete draft text in your reply; call the "
        "write tool to persist once the draft is settled. When you call a write "
        "tool, your reply must still contain the full draft content the user can "
        "read. Never invent tool results. If a task needs no tool, answer directly. "
        f"Answer in the user's language ({lang})."
    )


async def _resolve_model(client: FusionMLXClient, requested: str) -> str:
    if requested:
        return requested
    env_model = os.environ.get("FUSION_OFFICE_CHAT_MODEL", "")
    if env_model:
        return env_model
    try:
        models = await client.list_models()
        for m in models or []:
            mid = m.get("id", m.get("model", ""))
            if mid:
                return mid
    except Exception as e:
        logger.debug(f"list_models failed, using fallback model: {e}")
    return "qwen3.5-9b"


class OfficeChatAgentNode(BaseNode):
    # office.chat_agent — bounded model tool loop over real office-api ops.
    name = "office_chat_agent"
    display_name = "办公对话智能体"  # i18n: user-facing
    description = "Conversational office agent: model-selected docx/pptx/xlsx tool calls on real fusion-office APIs"
    icon = "chat"
    default_label = "办公对话"  # i18n: user-facing
    category = NodeCategory.FUSION_ECOSYSTEM

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._mlx: FusionMLXClient | None = None

    def mlx(self) -> FusionMLXClient:
        if self._mlx is None:
            self._mlx = FusionMLXClient()
        return self._mlx

    def get_params_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "messages_json": {"type": "string", "description": "JSON array of {role, content} ending with user"},
                "locale": {"type": "string", "enum": ["zh", "en"], "default": "zh"},
                "max_turns": {"type": "integer", "default": _DEFAULT_MAX_TURNS},
                "model": {"type": "string", "default": ""},
                "office_api_url": {"type": "string", "default": ""},
            },
            "required": ["messages_json"],
        }

    async def execute(self, inputs: Dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        try:
            history = _parse_messages(str(params.get("messages_json") or "[]"))
        except (ValueError, json.JSONDecodeError) as e:
            return NodeResult(status=NodeStatus.FAILED, error=str(e), summary="bad messages_json")
        locale = "en" if str(params.get("locale") or "zh") == "en" else "zh"
        try:
            max_turns = max(1, min(12, int(params.get("max_turns") or _DEFAULT_MAX_TURNS)))
        except (TypeError, ValueError):
            max_turns = _DEFAULT_MAX_TURNS

        client = self.mlx()
        model = await _resolve_model(client, str(params.get("model") or ""))
        messages: List[Dict[str, Any]] = [{"role": "system", "content": _system_prompt(locale)}, *history]
        tool_trace: List[Dict[str, Any]] = []
        artifact: Dict[str, Any] | None = None
        used_tokens = 0
        reply = ""

        for turn in range(max_turns):
            try:
                resp = await client.chat(model, messages, tools=TOOLS, max_tokens=4096)
            except Exception as e:
                logger.warning(f"[office_chat] model call failed turn={turn}: {e}")
                if turn == 0:
                    return NodeResult(status=NodeStatus.FAILED, error=str(e), summary="model call failed")
                reply = reply or ""
                break
            used_tokens += int(resp.usage.get("total_tokens") or 0)
            if not resp.tool_calls:
                reply = resp.content
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": resp.content or "",
                    "tool_calls": [
                        {
                            "id": tc.get("id", f"call_{turn}_{i}"),
                            "type": "function",
                            "function": tc.get("function", {}),
                        }
                        for i, tc in enumerate(resp.tool_calls)
                    ],
                }
            )
            if not reply:
                reply = resp.content or ""
            for i, tc in enumerate(resp.tool_calls):
                fn = tc.get("function") or {}
                tool_name = str(fn.get("name") or "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                result_payload = await self._run_tool(params, tool_name, args)
                ok = result_payload.get("ok") is True
                if ok and tool_name in ("write_document", "fill_document"):
                    artifact = {
                        "kind": "docx",
                        "path": result_payload.get("output_path", ""),
                        "sha256": result_payload.get("sha256", ""),
                    }
                if ok and tool_name == "write_slides":
                    artifact = {
                        "kind": "pptx",
                        "path": result_payload.get("output_path", ""),
                        "sha256": result_payload.get("sha256", ""),
                    }
                tool_trace.append(
                    {
                        "tool": tool_name,
                        "turn": turn,
                        "ok": ok,
                        "summary": str(result_payload.get("summary") or result_payload.get("error") or "")[:300],
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id", f"call_{turn}_{i}")),
                        "content": json.dumps(result_payload, ensure_ascii=False)[:_MAX_TOOL_RESULT_CHARS],
                    }
                )
        else:
            logger.warning(f"[office_chat] tool loop hit max_turns={max_turns}, returning accumulated reply")

        logger.info(
            f"[office_chat] done turns={len(tool_trace)} tools={len(tool_trace)} "
            f"artifact={artifact['kind'] if artifact else 'none'} tokens={used_tokens} chars={len(reply)}"
        )
        return NodeResult(
            status=NodeStatus.SUCCESS,
            data={
                "reply": reply,
                "tool_trace": tool_trace,
                "artifact": artifact,
                "used_tokens": used_tokens,
                "model": model,
            },
            summary=f"office chat reply ({len(reply)} chars, {len(tool_trace)} tool calls)",
        )

    @staticmethod
    def _doc_response(resp: httpx.Response, expected_media: str, op: str) -> Dict[str, Any] | None:
        # office-api answers with the document bytes + X-Office-Doc-SHA256; an
        # SPA catch-all or proxy answers 200 text/html — reject that as a
        # misrouted office-api instead of persisting garbage.
        media = resp.headers.get("Content-Type", "").split(";")[0].strip()
        if media != expected_media or not resp.headers.get("X-Office-Doc-SHA256"):
            return {"ok": False, "error": f"office-api {op} returned {media or 'unknown'} — real office-api required"}
        return None

    async def _write_output_path(self, args: Dict[str, Any], fallback_name: str) -> str:
        # Model-supplied paths may be relative — normalize into the default
        # office home so files never land in the process cwd.
        raw = str(args.get("output_path") or "")
        if raw and not raw.startswith("~") and not raw.startswith("/"):
            default_dir = Path.home() / ".fusion-cowork" / "office"
            return str(default_dir / raw)
        return raw

    async def _run_tool(self, params: Dict[str, Any], tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        base = _office_base(params)
        try:
            async with loopback_async_client(timeout=60.0) as client:
                if tool_name == "write_document":
                    markdown = str(args.get("markdown") or "")
                    if not markdown.strip():
                        return {"ok": False, "error": "markdown is required"}
                    resp = await client.post(f"{base}/v1/docx/write", data={"markdown": markdown})
                    if resp.status_code != 200:
                        return {"ok": False, "error": f"docx/write {resp.status_code}: {resp.text[:200]}"}
                    bad = self._doc_response(
                        resp, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx/write"
                    )
                    if bad:
                        return bad
                    out_path = _write_output(
                        await self._write_output_path(args, "chat-document.docx"), resp.content, "chat-document.docx"
                    )
                    return {
                        "ok": True,
                        "output_path": out_path,
                        "sha256": resp.headers.get("X-Office-Doc-SHA256", ""),
                        "bytes": len(resp.content),
                        "summary": f"created docx ({len(resp.content)} bytes)",
                    }
                if tool_name == "fill_document":
                    file_path = str(args.get("file_path") or "")
                    values = args.get("values")
                    if not file_path or not isinstance(values, dict):
                        return {"ok": False, "error": "file_path and values are required"}
                    resp = await client.post(
                        f"{base}/v1/docx/fill",
                        data={"values": json.dumps(values, ensure_ascii=False)},
                        files={
                            "file": (
                                file_path.rsplit("/", 1)[-1],
                                _read_file(file_path),
                                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            )
                        },
                    )
                    if resp.status_code != 200:
                        return {"ok": False, "error": f"docx/fill {resp.status_code}: {resp.text[:200]}"}
                    bad = self._doc_response(
                        resp, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx/fill"
                    )
                    if bad:
                        return bad
                    out_path = _write_output(
                        await self._write_output_path(args, "chat-filled.docx"), resp.content, "chat-filled.docx"
                    )
                    unfilled = [p for p in resp.headers.get("X-Office-Unfilled", "").split(",") if p]
                    return {
                        "ok": True,
                        "output_path": out_path,
                        "sha256": resp.headers.get("X-Office-Doc-SHA256", ""),
                        "unfilled": unfilled,
                        "summary": f"filled docx ({len(resp.content)} bytes, unfilled={len(unfilled)})",
                    }
                if tool_name == "parse_document":
                    file_path = str(args.get("file_path") or "")
                    if not file_path:
                        return {"ok": False, "error": "file_path is required"}
                    resp = await client.post(
                        f"{base}/v1/docx/parse",
                        files={
                            "file": (
                                file_path.rsplit("/", 1)[-1],
                                _read_file(file_path),
                                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            )
                        },
                    )
                    if resp.status_code != 200:
                        return {"ok": False, "error": f"docx/parse {resp.status_code}: {resp.text[:200]}"}
                    blocks = resp.json().get("blocks") or []
                    return {"ok": True, "blocks": blocks, "summary": f"parsed {len(blocks)} blocks"}
                if tool_name == "write_slides":
                    slides_raw = str(args.get("slides") or "")
                    try:
                        slides = json.loads(slides_raw)
                        if not isinstance(slides, list):
                            raise ValueError("slides must be a JSON array")
                    except (ValueError, json.JSONDecodeError) as e:
                        return {"ok": False, "error": f"bad slides payload: {e}"}
                    resp = await client.post(f"{base}/v1/pptx/write", data={"slides": slides_raw})
                    if resp.status_code != 200:
                        return {"ok": False, "error": f"pptx/write {resp.status_code}: {resp.text[:200]}"}
                    bad = self._doc_response(
                        resp, "application/vnd.openxmlformats-officedocument.presentationml.presentation", "pptx/write"
                    )
                    if bad:
                        return bad
                    out_path = _write_output(
                        await self._write_output_path(args, "chat-slides.pptx"), resp.content, "chat-slides.pptx"
                    )
                    return {
                        "ok": True,
                        "output_path": out_path,
                        "sha256": resp.headers.get("X-Office-Doc-SHA256", ""),
                        "slide_count": resp.headers.get("X-Office-Slide-Count", ""),
                        "bytes": len(resp.content),
                        "summary": f"created pptx ({len(resp.content)} bytes)",
                    }
                if tool_name == "parse_slides":
                    file_path = str(args.get("file_path") or "")
                    if not file_path:
                        return {"ok": False, "error": "file_path is required"}
                    resp = await client.post(
                        f"{base}/v1/pptx/parse",
                        files={
                            "file": (
                                file_path.rsplit("/", 1)[-1],
                                _read_file(file_path),
                                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                            )
                        },
                    )
                    if resp.status_code != 200:
                        return {"ok": False, "error": f"pptx/parse {resp.status_code}: {resp.text[:200]}"}
                    slides = resp.json().get("slides") or []
                    return {"ok": True, "slides": slides, "summary": f"parsed {len(slides)} slides"}
                if tool_name == "parse_spreadsheet":
                    file_path = str(args.get("file_path") or "")
                    if not file_path:
                        return {"ok": False, "error": "file_path is required"}
                    resp = await client.post(
                        f"{base}/v1/xlsx/parse",
                        files={
                            "file": (
                                file_path.rsplit("/", 1)[-1],
                                _read_file(file_path),
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            )
                        },
                    )
                    if resp.status_code != 200:
                        return {"ok": False, "error": f"xlsx/parse {resp.status_code}: {resp.text[:200]}"}
                    sheets = resp.json().get("sheets") or []
                    return {"ok": True, "sheets": sheets, "summary": f"parsed {len(sheets)} sheet(s)"}
                return {"ok": False, "error": f"unknown tool: {tool_name}"}
        except FileNotFoundError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            logger.warning(f"[office_chat] tool {tool_name} failed: {e}")
            return {"ok": False, "error": str(e)[:300]}


register_node(OfficeChatAgentNode)
