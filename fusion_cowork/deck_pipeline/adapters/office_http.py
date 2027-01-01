# issue #823: OfficeMCPPort adapter over fusion-office office-api /v1/decks/*.
# The httpx bodies are the same ones the existing OfficeDeckNode uses
# (issue #798); both callers go through this module so transport details
# (timeouts, headers, error mapping) live in exactly one place.

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

import httpx

from fusion_cowork._loopback_http import loopback_async_client
from fusion_cowork.deck_pipeline.ports import OfficeMCPPort

logger = logging.getLogger(__name__)

_DECK_TIMEOUT = 120.0


def _caller_identity_header(tenant_id: str = "", owner_id: str = "") -> str:
    # issue #870: fusion-office#143 requires a signed X-Fusion-Caller on every
    # deck route. cowork is a peer service and mints its own identity from env;
    # absent/short key = pre-#143 deployment, no header (old behavior kept).
    # issue #984: when the run carries end-user identity (#907), the claims
    # must be the run's (tenant_id, owner_id) so office-api registers the deck
    # to the delivering user; the static service identity is only the
    # fallback for peer deployments without user context.
    secret = os.environ.get("FUSION_OFFICE_IDENTITY_HMAC_KEY", "").strip()
    if len(secret.encode("utf-8")) < 32:
        return ""
    if owner_id:
        # full run-scoped end-user identity; never mix halves
        claims = {
            "tenant_id": tenant_id or os.environ.get("FUSION_OFFICE_TENANT_ID", "cowork"),
            "owner_id": owner_id,
            "role": "editor",
            "exp": int(time.time()) + 300,
        }
    else:
        claims = {
            "tenant_id": os.environ.get("FUSION_OFFICE_TENANT_ID", "cowork"),
            "owner_id": os.environ.get("FUSION_OFFICE_OWNER_ID", "cowork-service"),
            "role": "editor",
            "exp": int(time.time()) + 300,
        }
    encoded = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def _headers(trace_id: str, tenant_id: str = "", job_id: str = "", owner_id: str = "") -> dict[str, str]:
    headers: dict[str, str] = {}
    if trace_id:
        headers["x-trace-id"] = trace_id
    # issue #907: end-user identity/trace chain on every office call
    if tenant_id:
        headers["X-Tenant-Id"] = tenant_id
    if job_id:
        headers["X-Job-Id"] = job_id
    caller = _caller_identity_header(tenant_id, owner_id)
    if caller:
        headers["X-Fusion-Caller"] = caller
    return headers


async def _compile(
    client: httpx.AsyncClient,
    base_url: str,
    ast: dict[str, Any],
    strict_mode: bool,
    trace_id: str = "",
    tenant_id: str = "",
    job_id: str = "",
    owner_id: str = "",
) -> dict[str, Any]:
    body = {"ast": ast, "options": {"strict_mode": strict_mode}}
    resp = await client.post(
        f"{base_url}/v1/decks/compile", json=body, headers=_headers(trace_id, tenant_id, job_id, owner_id)
    )
    resp.raise_for_status()
    return resp.json()


async def _patch(
    client: httpx.AsyncClient,
    base_url: str,
    deck_id: str,
    expected_revision: int,
    operations: list[dict[str, Any]],
    rerender_affected: bool,
    preview_dpi: int,
    trace_id: str = "",
    tenant_id: str = "",
    job_id: str = "",
    owner_id: str = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "expected_revision": expected_revision,
        "operations": operations,
        "rerender_affected": rerender_affected,
        "preview_dpi": preview_dpi,
    }
    resp = await client.patch(
        f"{base_url}/v1/decks/{deck_id}/slides", json=body, headers=_headers(trace_id, tenant_id, job_id, owner_id)
    )
    if resp.status_code == 409:
        from fusion_cowork.deck_pipeline.state import RevisionMismatchError

        data = resp.json() if "json" in resp.headers.get("content-type", "") else {}
        manifest = data.get("manifest") or data.get("live_manifest") or {}
        raise RevisionMismatchError(
            latest_revision=int(manifest.get("latest_revision") or data.get("latest_revision") or 0),
            slide_manifest=manifest.get("slides") or data.get("slide_manifest") or [],
        )
    if resp.status_code == 422:
        from fusion_cowork.deck_pipeline.state import PatchRejectedError

        raise PatchRejectedError(f"patch rejected: {resp.text[:200]}")
    resp.raise_for_status()
    return resp.json()


async def _preview(
    client: httpx.AsyncClient,
    base_url: str,
    deck_id: str,
    revision: int,
    slide_ids: list[str],
    dpi: int,
    trace_id: str = "",
    tenant_id: str = "",
    job_id: str = "",
    owner_id: str = "",
) -> dict[str, Any]:
    body = {"revision": revision, "slide_ids": slide_ids, "dpi": dpi}
    resp = await client.post(
        f"{base_url}/v1/decks/{deck_id}/preview", json=body, headers=_headers(trace_id, tenant_id, job_id, owner_id)
    )
    if resp.status_code == 503:
        from fusion_cowork.deck_pipeline.state import RenderPoolUnavailableError

        raise RenderPoolUnavailableError(f"render pool unavailable: {resp.text[:200]}")
    resp.raise_for_status()
    return resp.json()


async def _schema(
    client: httpx.AsyncClient,
    base_url: str,
    theme_id: str,
    trace_id: str = "",
    tenant_id: str = "",
    job_id: str = "",
    owner_id: str = "",
) -> dict[str, Any]:
    resp = await client.get(
        f"{base_url}/v1/decks/schema",
        params={"theme_id": theme_id},
        headers=_headers(trace_id, tenant_id, job_id, owner_id),
    )
    resp.raise_for_status()
    return resp.json()


async def _manifest(
    client: httpx.AsyncClient,
    base_url: str,
    deck_id: str,
    trace_id: str = "",
    tenant_id: str = "",
    job_id: str = "",
    owner_id: str = "",
) -> tuple[int, list[dict[str, Any]]]:
    resp = await client.get(
        f"{base_url}/v1/decks/{deck_id}/manifest", headers=_headers(trace_id, tenant_id, job_id, owner_id)
    )
    resp.raise_for_status()
    body = resp.json()
    latest = int(body.get("latest_revision") or 0)
    slides = body.get("slides") or []
    return latest, slides


async def _artifact(
    client: httpx.AsyncClient,
    base_url: str,
    deck_id: str,
    trace_id: str = "",
    revision: int | None = None,
    tenant_id: str = "",
    job_id: str = "",
    owner_id: str = "",
) -> bytes:
    params = {"revision": revision} if revision is not None else None
    resp = await client.get(
        f"{base_url}/v1/decks/{deck_id}/artifact",
        params=params,
        headers=_headers(trace_id, tenant_id, job_id, owner_id),
    )
    resp.raise_for_status()
    return resp.content


class OfficeHttpAdapter(OfficeMCPPort):
    def __init__(
        self,
        base_url: str,
        trace_id: str = "",
        timeout: float = _DECK_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
        tenant_id: str = "",
        owner_id: str = "",
    ):
        self._base_url = base_url.rstrip("/")
        self._trace_id = trace_id
        # issue #907: authenticated caller tenant (never a browser claim);
        # falls back to the service-level tenant env for peer deployments.
        self._tenant_id = tenant_id or os.environ.get("FUSION_OFFICE_TENANT_ID", "")
        # issue #984: run-scoped end-user owner for the signed caller claims.
        self._owner_id = owner_id
        self._client = loopback_async_client(timeout=timeout, transport=transport)
        logger.info(
            f"OfficeHttpAdapter init base={self._base_url} trace={trace_id[:12] or '-'} tenant={self._tenant_id or '-'} owner={self._owner_id or '-'}"
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_deck_schema(self, job_id: str, theme_id: str = "tech_dark") -> dict[str, Any]:
        logger.info(f"office.get_deck_schema job={job_id} theme={theme_id}")
        return await _schema(
            self._client, self._base_url, theme_id, self._trace_id, self._tenant_id, job_id, self._owner_id
        )

    async def compile_deck(self, job_id: str, ast: dict[str, Any], strict_mode: bool = False) -> dict[str, Any]:
        logger.info(f"office.compile_deck job={job_id} strict={strict_mode} slides={len(ast.get('slides', []))}")
        return await _compile(
            self._client, self._base_url, ast, strict_mode, self._trace_id, self._tenant_id, job_id, self._owner_id
        )

    async def render_preview(
        self, job_id: str, deck_id: str, revision: int, slide_ids: list[str], dpi: int = 150
    ) -> dict[str, Any]:
        logger.info(f"office.render_preview job={job_id} deck={deck_id} rev={revision} dpi={dpi}")
        return await _preview(
            self._client,
            self._base_url,
            deck_id,
            revision,
            slide_ids,
            dpi,
            self._trace_id,
            self._tenant_id,
            job_id,
            self._owner_id,
        )

    async def patch_slide(
        self,
        job_id: str,
        deck_id: str,
        expected_revision: int,
        operations: list[dict[str, Any]],
        rerender_affected: bool = False,
        preview_dpi: int = 150,
    ) -> dict[str, Any]:
        logger.info(f"office.patch_slide job={job_id} deck={deck_id} rev={expected_revision} ops={len(operations)}")
        return await _patch(
            self._client,
            self._base_url,
            deck_id,
            expected_revision,
            operations,
            rerender_affected,
            preview_dpi,
            self._trace_id,
            self._tenant_id,
            job_id,
            self._owner_id,
        )

    async def get_manifest(self, job_id: str, deck_id: str) -> tuple[int, list[dict[str, Any]]]:
        logger.info(f"office.get_manifest job={job_id} deck={deck_id}")
        return await _manifest(
            self._client, self._base_url, deck_id, self._trace_id, self._tenant_id, job_id, self._owner_id
        )

    async def fetch_render_bytes(self, uri: str) -> bytes:
        # issue #906: studio visual-qa needs slide PNGs; preview renders carry
        # relative image_uri values on the same office origin. Absolute URLs
        # pass through untouched; relative ones resolve against the base URL.
        url = uri if uri.startswith("http://") or uri.startswith("https://") else f"{self._base_url}{uri}"
        logger.info(f"office.fetch_render uri={uri[:120]}")
        resp = await self._client.get(url, headers=_headers(self._trace_id, self._tenant_id, owner_id=self._owner_id))
        resp.raise_for_status()
        return resp.content

    async def download_artifact(self, deck_id: str, revision: int | None = None) -> bytes:
        logger.info(f"office.download_artifact deck={deck_id} revision={revision or 'latest'}")
        # issue #984: keyword args — the positional form previously slotted
        # owner_id into job_id (revision shifts the tail by one), silently
        # downgrading the download to the service identity (403).
        return await _artifact(
            self._client,
            self._base_url,
            deck_id,
            trace_id=self._trace_id,
            revision=revision,
            tenant_id=self._tenant_id,
            owner_id=self._owner_id,
        )
