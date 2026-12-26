# V2.2.1 execution-gateway Task 11 — execution.* UDS surface on the desk daemon.
# Contract: execution.start persists correlation before dispatch and returns the
# cowork run as executor run; start response loss surfaces start_unknown (lookup
# only); execution.cancel tombstones first and cancels downstream idempotently;
# execution.capability records/queries verified executors (fail-closed default);
# plain cowork.dispatch must not carry a production block (registry bypass guard).

from unittest.mock import AsyncMock, patch

import pytest

from fusion_cowork.server.correlation import CorrelationRegistry

WORKFLOW = "multi_step_research"
WF_PARAMS = {"query": "q", "max_results": 5}


def _req(**over):
    base = {
        "tenant_id": "t1",
        "run_id": "r1",
        "contract_version": 3,
        "milestone_id": "m1",
        "build_version": 7,
        "executor": "cowork",
        "budget_reservation_id": "res-1",
        "input_hash": "in-hash-1",
        "policy_binding_hash": "pol-1",
        "workflow_id": WORKFLOW,
        "params": dict(WF_PARAMS),
    }
    base.update(over)
    return base


def _desk_with_execution(tmp_path, verified=True, **registry_kw):
    from fusion_cowork.server.correlation_rpc import VerifiedCapabilityStore, install_execution_handlers
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    store = VerifiedCapabilityStore(path=tmp_path / "caps.json")
    if verified:
        store.record("cowork", "cap-h-1", "2026-12-24T00:00:00Z")
    registry_kw.setdefault("capability_source", store.is_verified)
    registry = CorrelationRegistry(path=tmp_path / "correlation.json", **registry_kw)
    install_execution_handlers(rpc, registry=registry, capability_store=store)
    return rpc, registry


@pytest.mark.asyncio
async def test_execution_start_persists_then_dispatches(tmp_path):
    from fusion_cowork.server.web_api import RunRegistry

    rpc, registry = _desk_with_execution(tmp_path)
    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        out = await rpc._handlers["execution.start"](_req())
    assert out["state"] == "started"
    assert out["executor_run_id"].startswith("run_")
    assert out["correlation"] == {"tenant_id": "t1", "run_id": "r1"}
    fact = registry.lookup("t1", "r1")
    assert fact["state"] == "started"
    assert fact["executor_run_id"] == out["executor_run_id"]
    # status surface stays self-consistent (spec R1)
    record = await rpc._handle_cowork_run_status({"run_id": out["executor_run_id"]})
    assert record["run_id"] == out["executor_run_id"]


@pytest.mark.asyncio
async def test_execution_start_replay_returns_original_run(tmp_path):
    from fusion_cowork.server.web_api import RunRegistry

    rpc, _ = _desk_with_execution(tmp_path)
    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        first = await rpc._handlers["execution.start"](_req())
        second = await rpc._handlers["execution.start"](_req())
    assert second["executor_run_id"] == first["executor_run_id"]


@pytest.mark.asyncio
async def test_execution_start_response_loss_surfaces_start_unknown(tmp_path):
    from fusion_cowork.server.web_api import RunRegistry

    rpc, registry = _desk_with_execution(tmp_path)
    # response loss: the dispatch itself never returns an outcome
    with patch.object(RunRegistry, "start", side_effect=OSError("dispatch socket died before response")):
        out = await rpc._handlers["execution.start"](_req())
    assert out["code"] == "start_unknown"
    assert out["state"] == "start_unknown"
    assert registry.lookup("t1", "r1")["state"] == "start_unknown"
    # retry after response loss must not start again — only lookup proceeds
    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        retry = await rpc._handlers["execution.start"](_req())
    assert retry["state"] == "start_unknown"
    assert "executor_run_id" not in retry or not retry["executor_run_id"]


@pytest.mark.asyncio
async def test_execution_lookup_and_cancel(tmp_path):
    from fusion_cowork.server.web_api import RunRegistry

    rpc, registry = _desk_with_execution(tmp_path)
    absent = await rpc._handlers["execution.lookup"]({"tenant_id": "t1", "run_id": "nope"})
    assert absent["state"] == "absent"

    with patch.object(RunRegistry, "_execute", new_callable=AsyncMock):
        out = await rpc._handlers["execution.start"](_req())
        fact = await rpc._handlers["execution.lookup"]({"tenant_id": "t1", "run_id": "r1"})
    assert fact["state"] == "started"
    assert fact["executor_run_id"] == out["executor_run_id"]

    cancels = []

    def _cancel(run_id):
        cancels.append(run_id)
        return True

    with patch.object(rpc._get_dispatch_registry(), "cancel", side_effect=_cancel):
        cfact = await rpc._handlers["execution.cancel"]({"tenant_id": "t1", "run_id": "r1"})
    assert cfact["tombstoned"] is True
    assert cfact["acknowledged"] is True
    assert cancels == [out["executor_run_id"]]
    # idempotent second cancel issues no downstream cancel
    cfact2 = await rpc._handlers["execution.cancel"]({"tenant_id": "t1", "run_id": "r1"})
    assert cfact2["tombstoned"] is True
    assert cancels == [out["executor_run_id"]]


@pytest.mark.asyncio
async def test_execution_capability_fail_closed_and_record(tmp_path):
    rpc, registry = _desk_with_execution(tmp_path, verified=False)  # empty capability store → unverified
    out = await rpc._handlers["execution.start"](_req())
    assert out["state"] == "unsupported"  # never silent success
    assert registry.lookup("t1", "r1")["state"] == "unsupported"

    recorded = await rpc._handlers["execution.capability"](
        {"record": {"executor": "cowork", "capability_hash": "cap-h-1", "verified_at": "2026-12-24T00:00:00Z"}}
    )
    assert recorded["recorded"] is True
    listing = await rpc._handlers["execution.capability"]({})
    assert [c["executor"] for c in listing["capabilities"]] == ["cowork"]


@pytest.mark.asyncio
async def test_cowork_dispatch_rejects_production_bypass(tmp_path):
    rpc, _ = _desk_with_execution(tmp_path)
    out = await rpc._handle_cowork_dispatch(
        {"workflow_id": WORKFLOW, "params": dict(WF_PARAMS), "production": {"tenant_id": "t1"}}
    )
    assert out["code"] == "production_use_execution_start"
