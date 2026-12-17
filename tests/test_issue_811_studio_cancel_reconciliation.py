# issue #811 (cowork slice): StudioRunNode cancel reconciliation — propagate cowork
# budget/lease cancellation to agent-studio's documented cancel endpoint, persist a
# durable cancel intent when the cancel RPC fails, reconcile pending intents on the
# next execute, and map cancel_requested/paused/outcome_unknown explicitly.

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from fusion_cowork.engine.node import NodeConfig, NodeStatus
from fusion_cowork.nodes.ecosystem import studio_node
from fusion_cowork.nodes.ecosystem.studio_node import StudioRunNode


def _intent_path(monkeypatch, tmp_path):
    path = tmp_path / "studio_cancel_intents.jsonl"
    monkeypatch.setenv("FUSION_COWORK_STUDIO_CANCEL_INTENTS_PATH", str(path))
    return path


def _patch_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    orig_init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = transport
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)


def _make_node(**extra):
    params = {"input": "summarize inbox", "agent_id": "a1", "poll_interval": 0.01, "timeout": 30.0, **extra}
    return StudioRunNode(node_id="s1", config=NodeConfig(params=params))


@pytest.mark.asyncio
async def test_cancel_run_posts_documented_cancel_endpoint(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        return httpx.Response(200, json={"run_id": "run-9", "status": "canceled"})

    _patch_transport(monkeypatch, handler)
    async with httpx.AsyncClient(base_url="http://127.0.0.1:11442") as client:
        payload = await studio_node._cancel_run(client, "run-9")
    assert seen == {"path": "/v1/runs/run-9/cancel", "method": "POST"}
    assert payload["status"] == "canceled"


@pytest.mark.asyncio
async def test_cowork_cancellation_propagates_cancel_to_studio(monkeypatch, tmp_path):
    _intent_path(monkeypatch, tmp_path)
    first_poll = asyncio.Event()
    polls = {"n": 0}
    hits = {"cancel": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"run_id": "run-10", "status": "pending", "deduped": False})
        if request.url.path == "/v1/runs/run-10":
            polls["n"] += 1
            if polls["n"] >= 2:
                first_poll.set()
            return httpx.Response(200, json={"run_id": "run-10", "status": "running"})
        if request.url.path == "/v1/runs/run-10/cancel":
            hits["cancel"] += 1
            return httpx.Response(200, json={"run_id": "run-10", "status": "canceled"})
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    node = _make_node()
    task = asyncio.create_task(node.execute({}))
    await asyncio.wait_for(first_poll.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hits["cancel"] == 1


@pytest.mark.asyncio
async def test_cancel_rpc_failure_persists_durable_intent(monkeypatch, tmp_path):
    path = _intent_path(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"run_id": "run-11", "status": "pending", "deduped": False})
        if request.url.path == "/v1/runs/run-11":
            return httpx.Response(200, json={"run_id": "run-11", "status": "running"})
        if request.url.path == "/v1/runs/run-11/cancel":
            return httpx.Response(500, json={"error": "not cancelable"})
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    node = _make_node()
    task = asyncio.create_task(node.execute({}))
    await asyncio.sleep(0.08)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run-11"
    assert "reason" in rows[0]


@pytest.mark.asyncio
async def test_cancel_rpc_success_leaves_no_intent(monkeypatch, tmp_path):
    path = _intent_path(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"run_id": "run-12", "status": "pending", "deduped": False})
        if request.url.path == "/v1/runs/run-12":
            return httpx.Response(200, json={"run_id": "run-12", "status": "running"})
        if request.url.path == "/v1/runs/run-12/cancel":
            return httpx.Response(200, json={"run_id": "run-12", "status": "canceled"})
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    node = _make_node()
    task = asyncio.create_task(node.execute({}))
    await asyncio.sleep(0.08)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not path.exists() or not path.read_text(encoding="utf-8").strip()


@pytest.mark.asyncio
async def test_reconcile_cancels_pending_intent_and_drops_it(monkeypatch, tmp_path):
    path = _intent_path(monkeypatch, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"run_id": "run-stale", "reason": "cowork-cancel: x", "ts": 1.0}) + "\n", encoding="utf-8"
    )
    hits = {"cancel": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs/run-stale/cancel":
            hits["cancel"] += 1
            return httpx.Response(200, json={"run_id": "run-stale", "status": "canceled"})
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    report = await studio_node._reconcile_cancel_intents()
    assert hits["cancel"] == 1
    assert report["canceled"] == ["run-stale"]
    assert report["pending"] == []
    assert not path.read_text(encoding="utf-8").strip()


@pytest.mark.asyncio
async def test_reconcile_keeps_intent_when_cancel_fails(monkeypatch, tmp_path):
    path = _intent_path(monkeypatch, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"run_id": "run-stuck", "reason": "cowork-cancel: x", "ts": 1.0}) + "\n", encoding="utf-8"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs/run-stuck/cancel":
            return httpx.Response(500, json={"error": "still draining"})
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    report = await studio_node._reconcile_cancel_intents()
    assert report["canceled"] == []
    assert report["pending"] == ["run-stuck"]
    assert "run-stuck" in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_reconcile_noop_without_intents_never_touches_network(monkeypatch, tmp_path):
    _intent_path(monkeypatch, tmp_path)
    report = await studio_node._reconcile_cancel_intents()
    assert report == {"canceled": [], "pending": []}


@pytest.mark.asyncio
async def test_execute_reconciles_pending_intents_on_start(monkeypatch, tmp_path):
    path = _intent_path(monkeypatch, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": "run-old", "reason": "cowork-cancel: x", "ts": 1.0}) + "\n", encoding="utf-8")
    hits = {"cancel": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs/run-old/cancel":
            hits["cancel"] += 1
            return httpx.Response(200, json={"run_id": "run-old", "status": "canceled"})
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"run_id": "run-13", "status": "pending", "deduped": False})
        if request.url.path == "/v1/runs/run-13":
            return httpx.Response(200, json={"run_id": "run-13", "status": "completed"})
        if request.url.path == "/v1/runs/run-13/result":
            return httpx.Response(
                200, json={"run_id": "run-13", "status": "completed", "artifacts": [], "last_error": ""}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    node = _make_node()
    result = await node.execute({})
    assert result.status == NodeStatus.SUCCESS
    assert hits["cancel"] == 1
    assert not path.read_text(encoding="utf-8").strip()


@pytest.mark.asyncio
async def test_outcome_unknown_maps_to_failed_not_success(monkeypatch, tmp_path):
    _intent_path(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"run_id": "run-14", "status": "pending", "deduped": False})
        if request.url.path == "/v1/runs/run-14":
            return httpx.Response(200, json={"run_id": "run-14", "status": "outcome_unknown"})
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    node = _make_node()
    result = await node.execute({})
    assert result.status == NodeStatus.FAILED
    assert result.data["status"] == "outcome_unknown"
    assert result.data["outcome_unknown"] is True


@pytest.mark.asyncio
async def test_cancel_requested_and_paused_keep_polling_until_completed(monkeypatch, tmp_path):
    _intent_path(monkeypatch, tmp_path)
    polls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"run_id": "run-15", "status": "pending", "deduped": False})
        if request.url.path == "/v1/runs/run-15":
            polls["n"] += 1
            statuses = ["running", "cancel_requested", "paused", "completed"]
            return httpx.Response(200, json={"run_id": "run-15", "status": statuses[min(polls["n"] - 1, 3)]})
        if request.url.path == "/v1/runs/run-15/result":
            return httpx.Response(
                200, json={"run_id": "run-15", "status": "completed", "artifacts": ["a1"], "last_error": ""}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_transport(monkeypatch, handler)
    node = _make_node()
    result = await node.execute({})
    assert result.status == NodeStatus.SUCCESS
    assert polls["n"] == 4
