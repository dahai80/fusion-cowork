from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from fusion_cowork.artifacts_client import ArtifactsClient, IngestRequest, RenderRequest, compute_spec_hash


def test_compute_spec_hash_determinism():
    first = compute_spec_hash("# PRD\nFeature A", "# Arch\nPlan A")
    same = compute_spec_hash("  # PRD\nFeature A\n\n", "\n# Arch\nPlan A  ")
    changed = compute_spec_hash("# PRD\nFeature B", "# Arch\nPlan A")
    assert first == same
    assert first != changed
    assert (
        first == "sha256:" + hashlib.sha256(b"# PRD\nFeature A\n---FUSION-SPEC-BOUNDARY---\n# Arch\nPlan A").hexdigest()
    )


def test_render_deliverable_http_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def fake_post(self: httpx.AsyncClient, url: str, json: dict[str, Any]):
        captured["url"] = url
        captured["json"] = json
        return httpx.Response(
            status_code=200,
            request=httpx.Request("POST", url),
            json={
                "order_id": "order-101",
                "artifact_kind": "prd",
                "artifact_ref": "s3://fusion-artifacts/order-101/prd.pdf",
                "content_sha256": "sha256:deadbeef",
                "size_bytes": 4096,
                "render_duration_ms": 185,
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    client = ArtifactsClient(base_url="http://127.0.0.1:8090/", fallback_dir=tmp_path)
    req = RenderRequest(
        order_id="order-101",
        artifact_kind="prd",
        source_markdown="# PRD\nDetails",
        target_format="pdf",
        spec_hash="sha256:abc",
    )
    result = asyncio.run(client.render_deliverable(req))
    assert captured["url"] == "http://127.0.0.1:8090/v1/convert/render"
    assert captured["json"]["spec_hash"] == "sha256:abc"
    assert result.artifact_ref == "s3://fusion-artifacts/order-101/prd.pdf"
    assert result.size_bytes == 4096
    assert result.render_duration_ms == 185
    assert not (tmp_path / "order-101" / "prd.md").exists()


def test_render_deliverable_fallback_on_service_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def fake_post_error(self: httpx.AsyncClient, url: str, json: dict[str, Any]):
        raise httpx.ConnectError("connection refused", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post_error)
    client = ArtifactsClient(base_url="http://127.0.0.1:8090", fallback_dir=tmp_path)
    markdown = "# Technical Architecture\n- Service A\n- Service B"
    req = RenderRequest(order_id="order-102", artifact_kind="arch", source_markdown=markdown, target_format="pdf")
    result = asyncio.run(client.render_deliverable(req, allow_markdown_fallback=True))
    expected = (tmp_path / "order-102" / "arch.md").resolve()
    assert expected.read_text(encoding="utf-8") == markdown
    assert result.artifact_ref == f"file://{expected}"
    assert result.content_sha256 == f"sha256:{hashlib.sha256(markdown.encode()).hexdigest()}"
    assert result.size_bytes == len(markdown.encode("utf-8"))
    assert result.render_duration_ms == 0


def test_render_deliverable_raises_when_fallback_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def fake_post_503(self: httpx.AsyncClient, url: str, json: dict[str, Any]):
        return httpx.Response(status_code=503, request=httpx.Request("POST", url), text="service unavailable")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post_503)
    client = ArtifactsClient(base_url="http://127.0.0.1:8090", fallback_dir=tmp_path)
    req = RenderRequest(order_id="order-103", artifact_kind="quote", source_markdown="# Quote")
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client.render_deliverable(req, allow_markdown_fallback=False))
    assert not (tmp_path / "order-103").exists()


def test_ingest_document_http_success(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    async def fake_post(self: httpx.AsyncClient, url: str, json: dict[str, Any]):
        captured["url"] = url
        captured["json"] = json
        return httpx.Response(
            status_code=200,
            request=httpx.Request("POST", url),
            json={
                "order_id": "order-104",
                "markdown_content": "# Customer request\nExport PDF",
                "content_sha256": "sha256:123456",
                "artifact_ref": "file:///tmp/order-104/intake.md",
                "page_count": 3,
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    client = ArtifactsClient(base_url="http://127.0.0.1:8090")
    result = asyncio.run(client.ingest_document(IngestRequest(order_id="order-104", source_path="/uploads/spec.docx")))
    assert captured["url"] == "http://127.0.0.1:8090/v1/convert/ingest"
    assert captured["json"]["max_chars"] == 120_000
    assert result.page_count == 3
    assert result.markdown_content == "# Customer request\nExport PDF"


def test_order_id_cannot_escape_fallback_directory(tmp_path: Path):
    with pytest.raises(ValueError):
        RenderRequest(order_id="../escape", artifact_kind="prd", source_markdown="secret")
