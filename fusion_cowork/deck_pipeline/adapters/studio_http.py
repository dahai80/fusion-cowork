# issue #906: AgentStudioPort transport over the fusion-agent-studio role HTTP
# service (studio#921). The four roles (researcher/editor/patch/visual-qa) run
# as authenticated async jobs: submit (202) -> poll status -> fetch result.
# Cowork owns no role prompts and performs no direct model completions —
# cognitive ownership stays with agent-studio per the frozen architecture.
# Failure paths fail visible: submit errors, poll timeouts and role failures
# raise; callers degrade via explicit flags, never silently.

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable

import httpx

from fusion_cowork._loopback_http import loopback_async_client
from fusion_cowork.deck_pipeline.ports import AgentStudioPort

logger = logging.getLogger(__name__)

_DEFAULT_STUDIO_URL = "http://127.0.0.1:11442"  # product-level call (roadmap §6)

# port method -> studio role name -> key holding the payload in the result body
_ROLE_RESULT_KEYS = {
    "run_researcher": ("researcher", "dossier"),
    "plan_ast_chunked": ("editor", "deck"),
    "generate_slide_patches": ("patch", "operations"),
    "run_visual_qa": ("visual-qa", "slide_assessments"),
}


class RoleRunFailed(RuntimeError):
    # studio reported the role run failed; carries the studio error object
    def __init__(self, role: str, error: dict[str, Any]):
        message = str(error.get("message") or error)
        super().__init__(f"studio role run failed role={role}: {message}")
        self.role = role
        self.error = error


class RoleRunTimeout(RuntimeError):
    def __init__(self, role: str, run_id: str, timeout_s: float):
        super().__init__(f"studio role run did not finish in {timeout_s:.0f}s role={role} run_id={run_id}")
        self.role = role
        self.run_id = run_id


def _env_float(name: str, default: str) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else float(default)


class StudioHttpAdapter(AgentStudioPort):
    def __init__(
        self,
        base_url: str = "",
        trace_id: str = "",
        api_key: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        poll_interval: float = 1.0,
        role_timeout: float | None = None,
        image_fetcher: Callable[[str], Awaitable[bytes]] | None = None,
        tenant_id: str = "",
        job_id: str = "",
    ):
        self._base_url = (
            base_url or os.environ.get("FUSION_AGENT_STUDIO_URL", "").strip() or _DEFAULT_STUDIO_URL
        ).rstrip("/")
        self._trace_id = trace_id
        # issue #907: authenticated caller identity — never a browser claim.
        self._tenant_id = tenant_id
        self._job_id = job_id
        self._api_key = (api_key or os.environ.get("FUSION_AGENT_STUDIO_API_KEY", "")).strip()
        self._poll_interval = max(poll_interval, 0.1)
        # issue #890 heritage: deck role runs are long (research/AST 90-150s on
        # local-GPU models) — 600s budget, overridable; applies to the whole
        # submit->result window now that studio owns the model call.
        self._role_timeout = float(
            role_timeout if role_timeout is not None else _env_float("FUSION_DECK_ROLE_TIMEOUT", "600")
        )
        self._image_fetcher = image_fetcher
        self._client = loopback_async_client(timeout=max(self._role_timeout, 60.0), transport=transport)
        logger.info(
            f"StudioHttpAdapter init base={self._base_url} trace={trace_id[:12] or '-'} "
            f"tenant={tenant_id or '-'} job={job_id or '-'} "
            f"role_timeout={self._role_timeout:.0f} auth={'key' if self._api_key else 'trusted'}"
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        if self._trace_id:
            headers["x-trace-id"] = self._trace_id
        # issue #907: end-user identity/trace chain on every studio call
        if self._tenant_id:
            headers["X-Tenant-Id"] = self._tenant_id
        if self._job_id:
            headers["X-Job-Id"] = self._job_id
        return headers

    async def _submit(self, role: str, body: dict[str, Any]) -> str:
        resp = await self._client.post(f"{self._base_url}/v1/roles/{role}/runs", json=body, headers=self._headers())
        if resp.status_code != 202:
            raise RuntimeError(
                f"studio role submit failed role={role} status={resp.status_code} body={resp.text[:200]}"
            )
        run_id = str(resp.json().get("run_id") or "")
        if not run_id:
            raise RuntimeError(f"studio role submit returned no run_id role={role}")
        logger.info(f"studio role submitted role={role} run_id={run_id} trace={self._trace_id[:12] or '-'}")
        return run_id

    async def _wait_result(self, role: str, run_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self._role_timeout
        while True:
            resp = await self._client.get(f"{self._base_url}/v1/roles/runs/{run_id}", headers=self._headers())
            if resp.status_code == 200:
                status = str(resp.json().get("status") or "")
                if status == "completed":
                    return await self._fetch_result(role, run_id)
                if status == "failed":
                    detail = await self._fetch_result(role, run_id)
                    raise RoleRunFailed(role, detail.get("error") or {"message": "role run failed"})
                # issue #907: studio-side cancellation (e.g. our own cancel call
                # after a wall-timeout) is terminal — never keep polling.
                if status == "cancelled":
                    raise RoleRunFailed(
                        role, {"code": "ROLE_RUN_CANCELLED", "message": f"role run {run_id} was cancelled"}
                    )
            elif resp.status_code == 404:
                raise RuntimeError(f"studio role run not found role={role} run_id={run_id}")
            if time.monotonic() > deadline:
                # issue #907: cascade the cancellation to studio before failing
                await self._cancel_run(role, run_id)
                raise RoleRunTimeout(role, run_id, self._role_timeout)
            await asyncio.sleep(self._poll_interval)

    async def _fetch_result(self, role: str, run_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"{self._base_url}/v1/roles/runs/{run_id}/result", headers=self._headers())
        if resp.status_code != 200:
            raise RuntimeError(f"studio role result fetch failed role={role} run_id={run_id} status={resp.status_code}")
        return resp.json()

    async def _cancel_run(self, role: str, run_id: str) -> None:
        # issue #907: best-effort cancel — 404/405 on pre-#907 studio builds is
        # not fatal, the wall-timeout error itself still surfaces.
        try:
            resp = await self._client.post(f"{self._base_url}/v1/roles/runs/{run_id}/cancel", headers=self._headers())
        except Exception as exc:
            logger.warning(f"studio role cancel failed role={role} run_id={run_id}: {exc}")
            return
        if resp.status_code >= 400:
            logger.warning(f"studio role cancel not accepted role={role} run_id={run_id} status={resp.status_code}")
        else:
            logger.info(f"studio role cancelled role={role} run_id={run_id}")

    async def _run_role(self, role: str, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        run_id = await self._submit(role, body)
        try:
            result_body = await self._wait_result(role, run_id)
        except asyncio.CancelledError:
            # issue #907: the run was cancelled upstream (web cancel, run
            # teardown) — cascade the cancellation to studio before re-raising
            # so no role task keeps burning tokens after the caller gave up.
            await self._cancel_run(role, run_id)
            raise
        result = result_body.get("result") or {}
        tokens = int(result.get("total_tokens") or 0)
        logger.info(f"studio role completed role={role} run_id={run_id} tokens={tokens}")
        return result, tokens

    async def run_researcher(
        self, job_id: str, prompt: str, gap_queries: list[str] | None = None, tenant_id: str = ""
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.run_researcher job={job_id} gaps={len(gap_queries or [])}")
        body: dict[str, Any] = {"prompt": prompt, "gap_queries": list(gap_queries or [])}
        # issue #934 privacy fence: tenant_id switches studio retrieval to the
        # private MCP mode; absent tenant = public bounded search.
        if tenant_id:
            body["tenant_id"] = tenant_id
        result, tokens = await self._run_role(_ROLE_RESULT_KEYS["run_researcher"][0], body)
        dossier = result.get(_ROLE_RESULT_KEYS["run_researcher"][1]) or {}
        return dossier, tokens

    async def plan_ast_chunked(
        self, job_id: str, prompt: str, schema: dict[str, Any], dossier: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.plan_ast_chunked job={job_id}")
        body = {"prompt": prompt, "schema": schema, "dossier": dossier or {}}
        result, tokens = await self._run_role(_ROLE_RESULT_KEYS["plan_ast_chunked"][0], body)
        deck = result.get(_ROLE_RESULT_KEYS["plan_ast_chunked"][1]) or {}
        return deck, tokens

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
        body = {
            "schema": schema,
            "current_ast": current_ast,
            "dirty_slide_ids": dirty_slide_ids,
            "gate_findings": diagnostics,
            "visual_defects": visual_defects,
            "patch_instructions": l1_instructions,
        }
        result, tokens = await self._run_role(_ROLE_RESULT_KEYS["generate_slide_patches"][0], body)
        operations = result.get(_ROLE_RESULT_KEYS["generate_slide_patches"][1]) or []
        if isinstance(operations, dict):
            operations = operations.get("operations") or operations.get("patches") or []
        return list(operations), tokens

    async def run_visual_qa(
        self,
        job_id: str,
        renders: list[dict[str, Any]],
        image_fetcher: Callable[[str], Awaitable[bytes]] | None = None,
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.run_visual_qa job={job_id} renders={len(renders)}")
        fetcher = image_fetcher or self._image_fetcher
        slides = []
        for render in renders:
            slide_id = str(render.get("slide_id") or "")
            if not slide_id:
                continue
            slides.append({"slide_id": slide_id, "image_b64": await self._render_image_b64(render, fetcher)})
        if not slides:
            raise RuntimeError(f"studio visual-qa requires at least one render with slide_id job={job_id}")
        body = {"slides": slides}
        result, tokens = await self._run_role(_ROLE_RESULT_KEYS["run_visual_qa"][0], body)
        keyed = result.get(_ROLE_RESULT_KEYS["run_visual_qa"][1]) or {}
        # studio returns assessments keyed by slide_id; the harness gate
        # consumes the list shape with slide_id present on each item.
        if isinstance(keyed, dict):
            assessments = []
            for slide_id, assessment in keyed.items():
                item = dict(assessment) if isinstance(assessment, dict) else {"assessment": assessment}
                item.setdefault("slide_id", slide_id)
                assessments.append(item)
        else:
            assessments = list(keyed)
        return {"slide_assessments": assessments}, tokens

    async def _render_image_b64(self, render: dict[str, Any], fetcher: Callable[[str], Awaitable[bytes]] | None) -> str:
        import base64

        if render.get("image_b64"):
            return str(render["image_b64"])
        uri = str(render.get("image_uri") or "")
        if not uri:
            raise RuntimeError(f"render for slide {render.get('slide_id')} has neither image_b64 nor image_uri")
        if fetcher is None:
            raise RuntimeError("no image fetcher attached; cannot resolve render image_uri")
        raw = await fetcher(uri)
        return base64.b64encode(raw).decode("ascii")
