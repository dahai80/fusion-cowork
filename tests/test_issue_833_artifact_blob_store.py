"""Issue #833: Core Artifact Blob Store — tenant-isolated, streaming API.

Contract (from the issue):
- tenant-isolated blob storage, artifact_id UUID-based
- POST /v1/artifacts streaming upload -> {artifact_id, size, sha256}
- GET /v1/artifacts/{id} streaming download, DELETE soft delete,
  GET meta, POST claim (claim is required so orphan TTL GC never eats
  an attached artifact)
- X-Tenant-Id required on every request; cross-tenant access -> 403
- size limit default 100MB; orphan TTL default 72h
"""

from __future__ import annotations

import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from fusion_cowork.artifacts.store import (
    ArtifactForbidden,
    ArtifactNotFound,
    ArtifactStore,
    ArtifactTooLarge,
)
from fusion_cowork.server import web_api

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
HDR = {"X-Tenant-Id": TENANT_A}


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(root=tmp_path / "artifacts", max_bytes=1024, orphan_ttl_hours=72)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "k-test")
    monkeypatch.delenv("FUSION_MEMORY_API_KEY", raising=False)
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    web_api._WEB_DIR = tmp_path / "web"
    app = web_api.create_web_app(
        dist_dir=tmp_path / "web",
        store_root=tmp_path / "store",
        space_data_dir=tmp_path / "space",
        artifacts_dir=tmp_path / "artifacts",
    )
    with TestClient(app, headers={"Authorization": "Bearer k-test"}) as c:
        yield c


@pytest.mark.asyncio
async def test_put_returns_uuid_size_sha256(store):
    payload = b"hello artifact"
    info = await store.put(TENANT_A, payload, content_type="text/plain")
    assert set(info) == {"artifact_id", "size", "sha256", "content_type", "created_at"}
    assert len(info["artifact_id"]) == 32
    assert info["size"] == len(payload)
    assert info["sha256"] == hashlib.sha256(payload).hexdigest()


@pytest.mark.asyncio
async def test_put_is_tenant_isolated_on_disk(store):
    info = await store.put(TENANT_A, b"x")
    blob = store.root / TENANT_A / info["artifact_id"]
    other = store.root / TENANT_B / info["artifact_id"]
    assert blob.is_file()
    assert not other.exists()


@pytest.mark.asyncio
async def test_meta_roundtrip(store):
    info = await store.put(TENANT_A, b"abc", content_type="application/pdf")
    meta = store.meta(info["artifact_id"], TENANT_A)
    assert meta["size"] == 3
    assert meta["content_type"] == "application/pdf"
    assert meta["tenant_id"] == TENANT_A
    assert meta["claimed"] is False


@pytest.mark.asyncio
async def test_meta_cross_tenant_forbidden(store):
    info = await store.put(TENANT_A, b"abc")
    with pytest.raises(ArtifactForbidden):
        store.meta(info["artifact_id"], TENANT_B)


@pytest.mark.asyncio
async def test_meta_missing_artifact(store):
    with pytest.raises(ArtifactNotFound):
        store.meta("0" * 32, TENANT_A)


@pytest.mark.asyncio
async def test_read_chunks_roundtrip(store):
    payload = bytes(range(256)) * 2
    info = await store.put(TENANT_A, payload)
    chunks = [chunk async for chunk in store.read_chunks(info["artifact_id"], TENANT_A)]
    assert b"".join(chunks) == payload


@pytest.mark.asyncio
async def test_read_chunks_cross_tenant_forbidden(store):
    info = await store.put(TENANT_A, b"abc")
    with pytest.raises(ArtifactForbidden):
        async for _ in store.read_chunks(info["artifact_id"], TENANT_B):
            pass


@pytest.mark.asyncio
async def test_put_rejects_oversize(store):
    with pytest.raises(ArtifactTooLarge):
        await store.put(TENANT_A, b"x" * 1025)


@pytest.mark.asyncio
async def test_put_oversize_leaves_no_partial_blob(store):
    with pytest.raises(ArtifactTooLarge):
        await store.put(TENANT_A, b"x" * 1025)
    tenants = [p.name for p in store.root.iterdir()]
    for tenant in tenants:
        assert not any(p.suffix != ".json" for p in (store.root / tenant).iterdir())


@pytest.mark.asyncio
async def test_delete_is_soft(store):
    info = await store.put(TENANT_A, b"abc")
    store.delete(info["artifact_id"], TENANT_A)
    with pytest.raises(ArtifactNotFound):
        store.meta(info["artifact_id"], TENANT_A)
    tombstone = store.root / TENANT_A / f"{info['artifact_id']}.json"
    assert tombstone.is_file()
    assert json.loads(tombstone.read_text())["deleted"] is True
    assert not (store.root / TENANT_A / info["artifact_id"]).exists()
    with pytest.raises(ArtifactNotFound):
        store.delete(info["artifact_id"], TENANT_A)


@pytest.mark.asyncio
async def test_delete_cross_tenant_forbidden(store):
    info = await store.put(TENANT_A, b"abc")
    with pytest.raises(ArtifactForbidden):
        store.delete(info["artifact_id"], TENANT_B)
    assert store.meta(info["artifact_id"], TENANT_A)["size"] == 3


@pytest.mark.asyncio
async def test_claim_marks_meta(store):
    info = await store.put(TENANT_A, b"abc")
    assert store.claim(info["artifact_id"], TENANT_A)["claimed"] is True
    assert store.meta(info["artifact_id"], TENANT_A)["claimed"] is True


def _age(store, artifact_id, tenant, seconds):
    p = store.root / tenant / f"{artifact_id}.json"
    meta = json.loads(p.read_text())
    meta["created_at"] -= seconds
    p.write_text(json.dumps(meta))


@pytest.mark.asyncio
async def test_gc_keeps_fresh_and_claimed(store):
    fresh = await store.put(TENANT_A, b"fresh")
    old = await store.put(TENANT_A, b"old")
    claimed_old = await store.put(TENANT_A, b"claimed-old")
    store.claim(claimed_old["artifact_id"], TENANT_A)
    _age(store, old["artifact_id"], TENANT_A, 73 * 3600)
    removed = store.gc(now=time.time())
    assert old["artifact_id"] in removed
    assert fresh["artifact_id"] not in removed
    assert claimed_old["artifact_id"] not in removed


@pytest.mark.asyncio
async def test_gc_removes_tombstones(store):
    info = await store.put(TENANT_A, b"dead")
    store.delete(info["artifact_id"], TENANT_A)
    _age(store, info["artifact_id"], TENANT_A, 73 * 3600)
    assert info["artifact_id"] in store.gc(now=time.time())


def test_http_upload_download_roundtrip(client, tmp_path):
    payload = b"stream me"
    resp = client.post(
        "/v1/artifacts",
        content=payload,
        headers={**HDR, "Content-Type": "text/plain"},
    )
    assert resp.status_code == 201, resp.text
    info = resp.json()
    assert info["size"] == len(payload)
    assert info["sha256"] == hashlib.sha256(payload).hexdigest()

    got = client.get(f"/v1/artifacts/{info['artifact_id']}", headers=HDR)
    assert got.status_code == 200
    assert got.content == payload

    meta = client.get(f"/v1/artifacts/{info['artifact_id']}/meta", headers=HDR)
    assert meta.status_code == 200
    assert meta.json()["size"] == len(payload)


def test_http_missing_tenant_header(client):
    resp = client.post("/v1/artifacts", content=b"x")
    assert resp.status_code == 400


def test_http_cross_tenant_download_403(client):
    info = client.post("/v1/artifacts", content=b"secret", headers=HDR).json()
    resp = client.get(f"/v1/artifacts/{info['artifact_id']}", headers={"X-Tenant-Id": TENANT_B})
    assert resp.status_code == 403
    resp = client.get(f"/v1/artifacts/{info['artifact_id']}/meta", headers={"X-Tenant-Id": TENANT_B})
    assert resp.status_code == 403
    resp = client.delete(f"/v1/artifacts/{info['artifact_id']}", headers={"X-Tenant-Id": TENANT_B})
    assert resp.status_code == 403


def test_http_download_missing_404(client):
    resp = client.get(f"/v1/artifacts/{'0' * 32}", headers=HDR)
    assert resp.status_code == 404


def test_http_delete_then_404(client):
    info = client.post("/v1/artifacts", content=b"bye", headers=HDR).json()
    assert client.delete(f"/v1/artifacts/{info['artifact_id']}", headers=HDR).status_code == 200
    assert client.get(f"/v1/artifacts/{info['artifact_id']}", headers=HDR).status_code == 404
    assert client.delete(f"/v1/artifacts/{info['artifact_id']}", headers=HDR).status_code == 404


def test_http_claim_endpoint(client):
    info = client.post("/v1/artifacts", content=b"keep", headers=HDR).json()
    resp = client.post(f"/v1/artifacts/{info['artifact_id']}/claim", headers=HDR)
    assert resp.status_code == 200
    assert resp.json()["claimed"] is True
    meta = client.get(f"/v1/artifacts/{info['artifact_id']}/meta", headers=HDR).json()
    assert meta["claimed"] is True


def test_http_invalid_tenant_header(client):
    resp = client.post("/v1/artifacts", content=b"x", headers={"X-Tenant-Id": "../evil"})
    assert resp.status_code == 400


def test_http_service_key_scope(client, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_SERVICE_KEY", "svc-key")
    resp = client.post(
        "/v1/artifacts",
        content=b"svc",
        headers={"X-Tenant-Id": TENANT_A, "Authorization": "Bearer svc-key"},
    )
    assert resp.status_code == 201, resp.text
