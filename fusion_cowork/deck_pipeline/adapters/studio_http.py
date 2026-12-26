# issue #906: AgentStudioPort adapter over the real agent-studio asynchronous
# role HTTP service (studio#921, mounted at /v1/roles/*). Submit/poll/result
# per role with trace/tenant/job propagation (issue #907). No direct model
# completion and no duplicated role prompt live in cowork anymore — cognitive
# ownership (researcher/editor/patch/visual-qa) belongs to agent-studio.

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
from typing import Any, Awaitable, Callable

import httpx

from fusion_cowork.deck_pipeline.ports import AgentStudioPort

logger = logging.getLogger(__name__)

_ROLE_RUN_PATHS = {
    "researcher": "/v1/roles/researcher/runs",
    "editor": "/v1/roles/editor/runs",
    "patch": "/v1/roles/patch/runs",
    "visual-qa": "/v1/roles/visual-qa/runs",
}

_TERMINAL_TASK_STATES = {"completed", "failed", "cancelled"}


class StudioRoleError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class StudioRoleTimeout(StudioRoleError):
    def __init__(self, role: str, run_id: str, timeout_s: float):
        super().__init__("ROLE_RUN_TIMEOUT", f"role {role} run {run_id} not terminal after {timeout_s:.0f}s")


def default_base_url() -> str:
    # product-level call (roadmap §6): role phase execution (researcher/editor/
    # patch/visual-qa) lives in the agent-studio daemon per issue #906 — the
    # deck pipeline consumes the role runs contract instead of MLX directly.
    return os.environ.get("FUSION_STUDIO_URL", "http://127.0.0.1:11442").rstrip("/")


def default_auth_token() -> str:
    return os.environ.get("FUSION_AGENT_STUDIO_API_KEY", "").strip()


def default_role_timeout() -> float:
    # Deck research/AST prompts run 90-150s on real local-GPU models (issue
    # #890); the async submit/poll contract means this bounds total wall time,
    # not a single HTTP request.
    return float(os.environ.get("FUSION_STUDIO_ROLE_TIMEOUT", "900"))


class StudioRoleAdapter(AgentStudioPort):
    def __init__(
        self,
        base_url: str = "",
        trace_id: str = "",
        tenant_id: str = "",
        job_id: str = "",
        auth_token: str = "",
        http_client: httpx.AsyncClient | None = None,
        poll_interval: float = 1.0,
        poll_timeout: float | None = None,
        artifact_fetcher: Callable[[str], Awaitable[bytes]] | None = None,
    ):
        self._base_url = base_url or default_base_url()
        self._trace_id = trace_id
        self._tenant_id = tenant_id
        self._job_id = job_id
        self._auth = auth_token or default_auth_token()
        self._client = http_client or httpx.AsyncClient(timeout=60.0)
        self._owns_client = http_client is None
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout if poll_timeout is not None else default_role_timeout()
        self._artifact_fetcher = artifact_fetcher
        logger.info(
            f"StudioRoleAdapter init base={self._base_url} trace={trace_id[:12] or '-'} "
            f"tenant={tenant_id or '-'} job={job_id or '-'} timeout={self._poll_timeout:.0f}s"
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._trace_id:
            headers["x-trace-id"] = self._trace_id
        if self._tenant_id:
            headers["X-Tenant-Id"] = self._tenant_id
        if self._job_id:
            headers["X-Job-Id"] = self._job_id
        if self._auth:
            headers["Authorization"] = f"Bearer {self._auth}"
        return headers

    async def _run_role(self, role: str, payload: dict[str, Any]) -> dict[str, Any]:
        path = _ROLE_RUN_PATHS.get(role)
        if path is None:
            raise StudioRoleError("ROLE_UNKNOWN", f"no transport path for role {role}")
        resp = await self._client.post(f"{self._base_url}{path}", json=payload, headers=self._headers())
        if resp.status_code == 503:
            raise StudioRoleError("ROLE_SERVICE_UNAVAILABLE", f"agent-studio rejected {role} submit: {resp.text[:200]}")
        resp.raise_for_status()
        body = resp.json()
        run_id = str(body.get("run_id") or "")
        if not run_id:
            raise StudioRoleError("ROLE_SUBMIT_INVALID", f"submit response missing run_id: {str(body)[:200]}")
        logger.info(f"studio role submitted: role={role} run={run_id} job={self._job_id or '-'}")
        return await self._await_result(role, run_id)

    async def _await_result(self, role: str, run_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self._poll_timeout
        while True:
            resp = await self._client.get(f"{self._base_url}/v1/roles/runs/{run_id}", headers=self._headers())
            resp.raise_for_status()
            status = str(resp.json().get("status") or "")
            if status in _TERMINAL_TASK_STATES:
                break
            if time.monotonic() > deadline:
                await self._cancel_run(run_id)
                raise StudioRoleTimeout(role, run_id, self._poll_timeout)
            await asyncio.sleep(self._poll_interval)
        result_resp = await self._client.get(f"{self._base_url}/v1/roles/runs/{run_id}/result", headers=self._headers())
        result_resp.raise_for_status()
        body = result_resp.json()
        if body.get("status") == "failed":
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            raise StudioRoleError(
                str(err.get("code") or "ROLE_RUN_FAILED"),
                str(err.get("message") or body.get("error") or "role run failed")[:300],
            )
        if body.get("status") != "completed":
            raise StudioRoleError("ROLE_RUN_CANCELLED", f"role run {run_id} ended as {body.get('status')}")
        return body.get("result") if isinstance(body.get("result"), dict) else {}

    async def _cancel_run(self, run_id: str) -> None:
        # issue #907: bounded escalation for in-flight role tasks. Best-effort:
        # studio deployments without the cancel route keep cooperative-only
        # semantics (404/405 logged, never fatal).
        try:
            resp = await self._client.post(f"{self._base_url}/v1/roles/runs/{run_id}/cancel", headers=self._headers())
            if resp.status_code in (404, 405):
                logger.warning(f"studio role cancel unsupported: run={run_id} status={resp.status_code}")
            else:
                logger.info(f"studio role cancel requested: run={run_id} status={resp.status_code}")
        except Exception as exc:
            logger.warning(f"studio role cancel failed: run={run_id} error={exc}")

    async def run_researcher(
        self, job_id: str, prompt: str, gap_queries: list[str] | None = None
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.run_researcher job={job_id} gaps={len(gap_queries or [])}")
        result = await self._run_role("researcher", {"prompt": prompt, "gap_queries": list(gap_queries or [])})
        return result.get("dossier") or {}, int(result.get("total_tokens") or 0)

    async def plan_ast_chunked(
        self, job_id: str, prompt: str, schema: dict[str, Any], dossier: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.plan_ast_chunked job={job_id}")
        result = await self._run_role("editor", {"prompt": prompt, "schema": schema, "dossier": dossier or {}})
        return result.get("deck") or {}, int(result.get("total_tokens") or 0)

    async def generate_slide_patches(
        self,
        job_id: str,
        schema: dict[str, Any],
        current_ast: dict[str, Any],
        dirty_slide_ids: list[str],
        diagnostics: list[dict[str, Any]],
        visual_defects: dict[str, list[str]],
        l1_instructions: dict[str, str],
    ) -> tuple[list[dict[str, Any]], int]:
        logger.info(f"studio.generate_slide_patches job={job_id} dirty={len(dirty_slide_ids)}")
        result = await self._run_role(
            "patch",
            {
                "schema": schema,
                "current_ast": current_ast,
                "dirty_slide_ids": dirty_slide_ids,
                "gate_findings": diagnostics,
                "visual_defects": visual_defects,
                "patch_instructions": l1_instructions,
            },
        )
        ops = result.get("operations") or []
        if not isinstance(ops, list):
            ops = []
        return ops, int(result.get("total_tokens") or 0)

    async def run_visual_qa(self, job_id: str, renders: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.run_visual_qa job={job_id} renders={len(renders)}")
        slides = await self._collect_slide_images(renders)
        result = await self._run_role(
            "visual-qa",
            {"slides": slides, "slide_layouts": {}, "theme_id": "default"},
        )
        # studio returns slide_assessments keyed by slide_id; the harness
        # visual gate consumes a report with a slide_assessments list of
        # dicts carrying slide_id — normalize to that shape.
        keyed = result.get("slide_assessments")
        if isinstance(keyed, dict):
            assessments = [{"slide_id": sid, **val} for sid, val in keyed.items() if isinstance(val, dict)]
        elif isinstance(keyed, list):
            assessments = [item for item in keyed if isinstance(item, dict)]
        else:
            assessments = []
        report = {"overall_score": result.get("overall_score", 0.0), "slide_assessments": assessments}
        return report, int(result.get("total_tokens") or 0)

    async def _collect_slide_images(self, renders: list[dict[str, Any]]) -> list[dict[str, str]]:
        # Preview renders reference office-api signed artifact URLs, not
        # inline bytes. Fetch each PNG and inline it as base64 for the
        # visual-qa role contract (SlideImageIn: slide_id + image_b64).
        slides: list[dict[str, str]] = []
        for index, render in enumerate(renders or []):
            slide_id = str(render.get("slide_id") or f"slide-{index}")
            image_b64 = str(render.get("image_b64") or "")
            if not image_b64:
                image_b64 = await self._fetch_render_b64(render)
            if not image_b64:
                logger.warning(f"studio visual-qa render unavailable: job={self._job_id} slide={slide_id}")
                continue
            slides.append({"slide_id": slide_id, "image_b64": image_b64})
        if not slides:
            raise StudioRoleError("ROLE_PAYLOAD_EMPTY", "no slide images available for visual QA")
        return slides

    async def _fetch_render_b64(self, render: dict[str, Any]) -> str:
        # Render bytes live on office-api (signed artifact URL); studio never
        # sees office storage, so fetch must go through the artifact fetcher.
        url_path = str(render.get("png_url") or render.get("image_url") or "")
        if not url_path or self._artifact_fetcher is None:
            return ""
        raw = await self._artifact_fetcher(url_path)
        if not raw:
            return ""
        return base64.b64encode(raw).decode("ascii")
