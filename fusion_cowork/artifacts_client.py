# issue #804: stateless document ingest/render boundary with deterministic spec hashes.
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Literal, Optional

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

ArtifactKind = Literal["intake_doc", "prd", "arch", "quote", "acceptance_report"]
RenderFormat = Literal["pdf", "html", "docx", "markdown"]
_ORDER_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"


class IngestRequest(BaseModel):
    order_id: str = Field(pattern=_ORDER_ID_PATTERN)
    source_path: str
    target_format: Literal["markdown"] = "markdown"
    max_chars: int = Field(default=120_000, ge=1_000)


class IngestResponse(BaseModel):
    order_id: str
    markdown_content: str
    content_sha256: str
    artifact_ref: str
    page_count: Optional[int] = None


class RenderRequest(BaseModel):
    order_id: str = Field(pattern=_ORDER_ID_PATTERN)
    artifact_kind: ArtifactKind
    source_markdown: str
    target_format: RenderFormat = "pdf"
    spec_hash: Optional[str] = None


class RenderResponse(BaseModel):
    order_id: str
    artifact_kind: ArtifactKind
    artifact_ref: str
    content_sha256: str
    size_bytes: int = Field(ge=0)
    render_duration_ms: int = Field(ge=0)


def compute_spec_hash(prd_markdown: str, arch_markdown: str) -> str:
    digest = hashlib.sha256()
    digest.update(prd_markdown.strip().encode("utf-8"))
    digest.update(b"\n---FUSION-SPEC-BOUNDARY---\n")
    digest.update(arch_markdown.strip().encode("utf-8"))
    return f"sha256:{digest.hexdigest()}"


class ArtifactsClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8090",
        timeout_sec: float = 30.0,
        fallback_dir: Optional[Path] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = float(timeout_sec)
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else Path.home() / ".fusion" / "artifacts"

    async def ingest_document(self, req: IngestRequest) -> IngestResponse:
        logger.info(f"artifact ingest requested: order={req.order_id} source={req.source_path}")
        async with httpx.AsyncClient(timeout=self.timeout_sec, trust_env=False) as client:
            response = await client.post(f"{self.base_url}/v1/convert/ingest", json=req.model_dump())
            response.raise_for_status()
            result = IngestResponse.model_validate(response.json())
        logger.info(f"artifact ingest completed: order={result.order_id} ref={result.artifact_ref}")
        return result

    async def render_deliverable(self, req: RenderRequest, *, allow_markdown_fallback: bool = True) -> RenderResponse:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec, trust_env=False) as client:
                response = await client.post(f"{self.base_url}/v1/convert/render", json=req.model_dump())
                response.raise_for_status()
                result = RenderResponse.model_validate(response.json())
            logger.info(
                f"artifact render completed: order={result.order_id} kind={result.artifact_kind} ref={result.artifact_ref}"
            )
            return result
        except httpx.HTTPError as exc:
            logger.warning(
                f"artifact render failed: order={req.order_id} kind={req.artifact_kind} "
                f"fallback={allow_markdown_fallback} error={exc}"
            )
            if not allow_markdown_fallback:
                raise
            return self._fallback_save_markdown(req)

    def _fallback_save_markdown(self, req: RenderRequest) -> RenderResponse:
        target_dir = self.fallback_dir / req.order_id
        target_dir.mkdir(parents=True, exist_ok=True)
        output = target_dir / f"{req.artifact_kind}.md"
        raw = req.source_markdown.encode("utf-8")
        output.write_bytes(raw)
        resolved = output.resolve()
        logger.warning(f"artifact Markdown fallback saved: order={req.order_id} path={resolved}")
        return RenderResponse(
            order_id=req.order_id,
            artifact_kind=req.artifact_kind,
            artifact_ref=f"file://{resolved}",
            content_sha256=f"sha256:{hashlib.sha256(raw).hexdigest()}",
            size_bytes=len(raw),
            render_duration_ms=0,
        )
