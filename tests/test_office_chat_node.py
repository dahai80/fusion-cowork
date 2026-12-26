# fusion-site#268: office_chat_agent node — bounded model tool loop over real
# office-api operations. CI-safe stubs: a canned ASGI app replaces office-api
# (httpx.ASGITransport injection, same pattern as test_issue_614) and a fake
# FusionMLXClient replays scripted tool-call turns.

import asyncio
import json

import httpx
import pytest

from fusion_cowork.engine.node import NodeConfig, NodeRegistry, NodeStatus


class _FakeLLMResponse:
    def __init__(self, content="", tool_calls=None, total_tokens=100):
        self.content = content
        self.tool_calls = tool_calls or []
        self.finish_reason = "tool_calls" if tool_calls else "stop"
        self.usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": total_tokens}


class _FakeMLX:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def chat(self, model, messages, tools=None, **kwargs):
        self.calls.append({"model": model, "messages": [dict(m) for m in messages], "tools": tools})
        return self.script.pop(0)

    async def list_models(self):
        return [{"id": "test-model"}]


def _office_stub_app():
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def docx_write(request: Request) -> Response:
        form = await request.form()
        markdown = form.get("markdown", "")
        return Response(
            content=f"docx-bytes:{markdown}".encode(),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"X-Office-Doc-SHA256": "sha-chat-doc"},
        )

    async def docx_parse(request: Request) -> JSONResponse:
        return JSONResponse({"blocks": [{"kind": "heading", "text": "chat doc"}]})

    async def pptx_write(request: Request) -> Response:
        return Response(
            content=b"pptx-bytes",
            media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            headers={"X-Office-Doc-SHA256": "sha-chat-pptx", "X-Office-Slide-Count": "2"},
        )

    return Starlette(
        routes=[
            Route("/v1/docx/write", docx_write, methods=["POST"]),
            Route("/v1/docx/parse", docx_parse, methods=["POST"]),
            Route("/v1/pptx/write", pptx_write, methods=["POST"]),
        ]
    )


@pytest.fixture()
def patch_office(monkeypatch, tmp_path):
    import fusion_cowork.nodes.office.office_chat_node as oc

    real_async_client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("timeout", None)
        return real_async_client(transport=httpx.ASGITransport(app=_office_stub_app()), base_url="http://stub")

    monkeypatch.setattr(oc.httpx, "AsyncClient", factory)
    monkeypatch.setattr(oc, "_write_output", lambda output_path, data, fallback: str(tmp_path / fallback))
    return oc


def _make(node_name="office_chat_agent", **params):
    return NodeRegistry.get(node_name)(f"n-{node_name}", NodeConfig(params=params))


def _run(node, inputs=None):
    return asyncio.run(node.execute(inputs or {}))


def _tool_call(name, args, call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class TestRegistration:
    def test_office_chat_agent_registered(self):
        assert NodeRegistry.get("office_chat_agent") is not None

    def test_office_chat_template_registered(self):
        from fusion_cowork.templates.template_manager import TemplateManager

        ids = {t.get("id") for t in TemplateManager().list_templates()}
        assert "office_chat" in ids


class TestDirectAnswer:
    def test_no_tool_calls_returns_reply_without_trace(self, patch_office):
        node = _make(messages_json=json.dumps([{"role": "user", "content": "what can you do?"}]))
        fake = _FakeMLX([_FakeLLMResponse(content="I can edit documents.")])
        node._mlx = fake
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert result.data["reply"] == "I can edit documents."
        assert result.data["tool_trace"] == []
        assert result.data["artifact"] is None

    def test_bad_messages_json_fails(self, patch_office):
        node = _make(messages_json="not-json")
        result = _run(node)
        assert result.status == NodeStatus.FAILED

    def test_messages_must_end_with_user(self, patch_office):
        node = _make(messages_json=json.dumps([{"role": "assistant", "content": "hi"}]))
        result = _run(node)
        assert result.status == NodeStatus.FAILED


class TestToolLoop:
    def test_write_document_tool_call_creates_artifact_and_feeds_result_back(self, patch_office, tmp_path):
        node = _make(messages_json=json.dumps([{"role": "user", "content": "write a doc titled 报告"}]))
        fake = _FakeMLX(
            [
                _FakeLLMResponse(
                    content="draft shown", tool_calls=[_tool_call("write_document", {"markdown": "# 报告\nbody"})]
                ),
                _FakeLLMResponse(content="done, docx created"),
            ]
        )
        node._mlx = fake
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert result.data["reply"] == "done, docx created"
        assert len(result.data["tool_trace"]) == 1
        assert result.data["tool_trace"][0]["ok"] is True
        assert result.data["artifact"]["kind"] == "docx"
        assert result.data["artifact"]["sha256"] == "sha-chat-doc"
        # The tool result message must be appended between the two model calls.
        second = fake.calls[1]["messages"]
        assert second[-1]["role"] == "tool"
        payload = json.loads(second[-1]["content"])
        assert payload["ok"] is True
        assert payload["sha256"] == "sha-chat-doc"
        # The assistant tool_calls turn must be present for OpenAI protocol validity.
        assert any(m.get("tool_calls") for m in second)

    def test_unknown_tool_records_failure_and_continues(self, patch_office):
        node = _make(messages_json=json.dumps([{"role": "user", "content": "do a thing"}]))
        fake = _FakeMLX(
            [
                _FakeLLMResponse(content="", tool_calls=[_tool_call("nonexistent_tool", {})]),
                _FakeLLMResponse(content="ok, handled"),
            ]
        )
        node._mlx = fake
        result = _run(node)
        assert result.status == NodeStatus.SUCCESS
        assert result.data["tool_trace"][0]["ok"] is False
        assert result.data["reply"] == "ok, handled"

    def test_max_turns_guard_stops_infinite_tool_loop(self, patch_office):
        looping = [
            _FakeLLMResponse(
                content="", tool_calls=[_tool_call("parse_document", {"file_path": "/tmp/x.docx"}, call_id=f"c{i}")]
            )
            for i in range(8)
        ]
        node = _make(messages_json=json.dumps([{"role": "user", "content": "loop"}]), max_turns=3)
        fake = _FakeMLX(looping)
        node._mlx = fake
        result = _run(node)
        # Loop must terminate with at most max_turns model calls, no hang, no raise.
        assert len(fake.calls) <= 3
        assert result.status == NodeStatus.SUCCESS

    def test_model_failure_on_first_turn_fails_node(self, patch_office):
        class _BrokenMLX:
            async def chat(self, *a, **k):
                raise RuntimeError("mlx down")

        node = _make(messages_json=json.dumps([{"role": "user", "content": "hi"}]))
        node._mlx = _BrokenMLX()
        result = _run(node)
        assert result.status == NodeStatus.FAILED


def test_doc_response_rejects_spa_html_placeholder(patch_office):
    # fusion-site#268: SPA catch-all (documents shell on :11485) answers 200
    # text/html for /v1/docx/write — must never be treated as a real document.
    from fusion_cowork.nodes.office import office_chat_node as oc

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}

        def __init__(self):
            self.content = b"<html>spa shell</html>"

    result = oc.OfficeChatAgentNode._doc_response(
        _FakeResp(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx/write"
    )
    assert result["ok"] is False
    assert "real office-api required" in result["error"]
