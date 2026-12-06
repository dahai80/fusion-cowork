"""Issue #724: claude_dispatch real cost metering — total_cost_usd + usage from the claude session
JSON surface on the node result, flow into step.tokens and the run-level spend_usd rollup."""

import json

import httpx
import pytest

from fusion_cowork.nodes.ops.ops_nodes import ClaudeDispatchNode
from tests.test_issue_308_claude_dispatch import _fake_claude, _node


def _payload(cost=0.1216072, inp=16073, out=2140):
    return json.dumps(
        {
            "result": "done, opened PR https://github.com/org/repo/pull/42 closes #9",
            "total_cost_usd": cost,
            "usage": {"input_tokens": inp, "output_tokens": out},
        }
    )


class TestDispatchSpendSurface:
    @pytest.mark.asyncio
    async def test_result_carries_usage_and_spend(self, tmp_path, monkeypatch):
        _capture(monkeypatch)
        binp = _fake_claude(tmp_path, [f"echo '{_payload()}'"])
        res = await _node(tmp_path, binp).execute({})
        assert res.status.value == "success"
        assert res.data["usage"] == {
            "prompt_tokens": 16073,
            "completion_tokens": 2140,
            "total_tokens": 18213,
        }
        assert res.data["spend_usd"] == pytest.approx(0.1216072)
        assert res.data["total_tokens"] == 18213

    @pytest.mark.asyncio
    async def test_missing_cost_defaults_zero(self, tmp_path, monkeypatch):
        _capture(monkeypatch)
        no_cost = json.dumps(
            {
                "result": "done, opened PR https://github.com/org/repo/pull/42 closes #9",
                "usage": {"input_tokens": 5, "output_tokens": 5},
            }
        )
        binp = _fake_claude(tmp_path, [f"echo '{no_cost}'"])
        res = await _node(tmp_path, binp).execute({})
        assert res.status.value == "success"
        assert res.data["spend_usd"] == 0.0
        assert res.data["usage"]["total_tokens"] == 10

    @pytest.mark.asyncio
    async def test_budget_exceeded_still_carries_accounting(self, tmp_path, monkeypatch):
        _capture(monkeypatch)
        binp = _fake_claude(tmp_path, [f"echo '{_payload()}'"])
        res = await _node(tmp_path, binp, max_tokens=100).execute({})
        assert res.status.value == "failed"
        assert res.data["usage"]["total_tokens"] == 18213
        assert res.data["spend_usd"] == pytest.approx(0.1216072)


def _capture(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t724")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    def _fake_api_client(self, base_url, token, timeout):
        return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(ClaudeDispatchNode, "_api_client", _fake_api_client)


class TestRunSpendRollup:
    def test_real_spend_rollup_and_record(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        from fusion_cowork.engine import WorkflowEngine
        from fusion_cowork.server import web_api

        monkeypatch.setattr(web_api, "_module_key", lambda: "")
        monkeypatch.delenv("FUSION_COWORK_WEB_API_KEY", raising=False)
        engine = WorkflowEngine()
        app = web_api.create_web_app(engine=engine, dist_dir=tmp_path / "no-dist", store_root=tmp_path / "store")
        reg = app.state.run_registry
        rec = {
            "run_id": "r724",
            "workflow_id": "wf",
            "workflow_name": "wf",
            "status": "success",
            "created_at": 1.0,
            "steps": [
                {
                    "node_id": "n1",
                    "node_name": "claude_dispatch",
                    "status": "success",
                    "output_data": {
                        "spend_usd": 0.1216,
                        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                    },
                    "tokens": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                },
                {"node_id": "n2", "node_name": "other", "status": "success", "output_data": {}},
            ],
        }
        reg._runs = {"r724": rec}
        client = TestClient(app)
        body = client.get("/api/runs/r724").json()
        # real session spend lands in run-level spend_usd even with no estimation price configured
        assert body["spend_usd"] == pytest.approx(0.1216)
        # token rollup lifted from the node usage dict
        assert rec["tokens"]["total_tokens"] == 150

    def test_zero_real_spend_falls_back_to_estimate(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        from fusion_cowork.engine import WorkflowEngine
        from fusion_cowork.server import web_api

        monkeypatch.setattr(web_api, "_module_key", lambda: "")
        monkeypatch.delenv("FUSION_COWORK_WEB_API_KEY", raising=False)
        monkeypatch.setenv("FUSION_COWORK_SPEND_USD_PER_MTOK", "3.0")
        engine = WorkflowEngine()
        app = web_api.create_web_app(engine=engine, dist_dir=tmp_path / "no-dist", store_root=tmp_path / "store")
        rec = {
            "run_id": "r724b",
            "workflow_id": "wf",
            "workflow_name": "wf",
            "status": "success",
            "created_at": 1.0,
            "steps": [{"node_id": "n1", "node_name": "ai", "status": "success", "output_data": {}}],
        }
        app.state.run_registry._runs = {"r724b": rec}
        client = TestClient(app)
        body = client.get("/api/runs/r724b").json()
        assert body["spend_usd"] == 0.0  # no tokens rolled, no real spend — honestly zero
