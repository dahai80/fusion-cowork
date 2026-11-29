# issue #671: delivery order artifact bundle — BuildArtifactNode runs the
# fusion-executor ArtifactBundleBuilder and records the manifest into the
# order artifacts JSON (image.tag/digest, manifest_sha256, signature, bundle
# file pointers, byte-identical passthrough); web surface serves the bundle
# summary + sha256-verified file downloads (order path + invite-gated path).
# Orders without a build keep artifacts.image absent (machine-checkable
# "no image tag, no card").

import hashlib
import json
import sys
import types

import pytest


def _stub_builder_module(monkeypatch, tmp_path):
    # fake fusion_executor.artifact_bundle so CI (no fusion-executor install)
    # exercises the same node wiring: build() bundles the given files and
    # writes artifact-manifest.json next to them
    mod = types.ModuleType("fusion_executor")
    ab = types.ModuleType("fusion_executor.artifact_bundle")

    class ArtifactError(RuntimeError):
        pass

    class ArtifactBundleConfig:
        def __init__(self, **kw):
            self.__dict__.update(kw)
            self.build_timeout_sec = kw.get("build_timeout_sec", 600.0)

        def image_tag(self):
            registry = self.__dict__.get("registry")
            return f"{registry}/{self.name}:{self.version}" if registry else f"{self.name}:{self.version}"

    class ArtifactBundleBuilder:
        def __init__(self, docker_bin="docker", extra_env=None):
            pass

        def build(self, cfg):
            from pathlib import Path as _P

            out_dir = _P(cfg.build_context) / "dist" / "artifacts"
            out_dir.mkdir(parents=True, exist_ok=True)
            files = {}
            for key, src in (("install_sh", cfg.install_sh), ("readme", cfg.readme)):
                if not src:
                    continue
                sp = tmp_path / src
                dest = out_dir / sp.name
                dest.write_bytes(sp.read_bytes())
                files[key] = {"path": str(dest), "sha256": hashlib.sha256(dest.read_bytes()).hexdigest()}
            manifest = {
                "name": cfg.name,
                "version": cfg.version,
                "created_at": "2026-11-29T00:00:00+0000",
                "files": files,
                "manifest_sha256": "a" * 64,
            }
            if getattr(cfg, "registry", None) and cfg.push:
                manifest["image"] = {"tag": cfg.image_tag(), "digest": "sha256:" + "b" * 64}
            if cfg.signing_key:
                manifest["signature"] = {"alg": "openssl-dgst-sha256", "key_id": "0123456789abcdef", "value": "sig=="}
            mp = out_dir / "artifact-manifest.json"
            mp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            return manifest

    ab.ArtifactError = ArtifactError
    ab.ArtifactBundleConfig = ArtifactBundleConfig
    ab.ArtifactBundleBuilder = ArtifactBundleBuilder
    mod.artifact_bundle = ab
    monkeypatch.setitem(sys.modules, "fusion_executor", mod)
    monkeypatch.setitem(sys.modules, "fusion_executor.artifact_bundle", ab)
    return ab


def _build_inputs(tmp_path):
    ctx = tmp_path / "ctx"
    ctx.mkdir(exist_ok=True)
    (ctx / "install.sh").write_text("#!/bin/sh\necho ok\n")
    return {
        "order_no": "",
        "name": "demo-widget",
        "version": "1.0.0",
        "build_context": str(ctx),
        "install_sh": str(ctx / "install.sh"),
    }


@pytest.fixture
def order_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "k671")
    monkeypatch.setenv("FUSION_COWORK_HITL_PAUSE", "0")
    from fastapi.testclient import TestClient

    from fusion_cowork.engine import PermissionLevel, PermissionManager, WorkflowEngine

    pm = PermissionManager(level=PermissionLevel.BYPASS)
    eng = WorkflowEngine(permission_manager=pm, hitl_pause=False)
    from fusion_cowork.server import web_api

    delivery_db = str(tmp_path / "delivery.db")
    app = web_api.create_web_app(
        engine=eng,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
        delivery_db_path=delivery_db,
    )
    auth = {"Authorization": "Bearer k671"}

    from fusion_cowork.delivery.store import OrderStore

    async def mk_order():
        store = OrderStore(delivery_db)
        await store.connect()
        try:
            order = await store.create_order(7, "web-app", "widget build", 1000)
        finally:
            await store.close()
        return order["order_no"]

    import asyncio

    order_no = asyncio.run(mk_order())
    with TestClient(app) as client:
        yield client, auth, order_no, delivery_db


class TestBuildArtifactNode:
    def test_build_records_manifest_no_image(self, order_env, tmp_path, monkeypatch):
        _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig, NodeStatus

        client, auth, order_no, delivery_db = order_env
        node = BuildArtifactNode(
            node_id="n1",
            config=NodeConfig(params=_build_inputs(tmp_path) | {"order_no": order_no, "db_path": delivery_db}),
        )
        res = _run(node.execute({}))
        assert res.status == NodeStatus.SUCCESS
        detail = client.get(f"/api/delivery/orders/{order_no}", headers=auth).json()
        a = detail["artifacts"]
        assert a["manifest_sha256"] == "a" * 64
        # no push requested -> no image key (negative path stays machine-checkable)
        assert "image" not in a
        assert set(a["bundle_files"].keys()) == {"install_sh", "manifest"}

    def test_build_with_push_records_image(self, order_env, tmp_path, monkeypatch):
        _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig, NodeStatus

        _client, _auth, order_no, delivery_db = order_env
        inputs = _build_inputs(tmp_path) | {
            "order_no": order_no,
            "registry": "reg.example.com",
            "push": True,
            "db_path": delivery_db,
        }
        res = _run(BuildArtifactNode(node_id="n1", config=NodeConfig(params=inputs)).execute({}))
        assert res.status == NodeStatus.SUCCESS
        assert res.data["image"]["tag"] == "reg.example.com/demo-widget:1.0.0"

    def test_missing_params_fail_loud(self, tmp_path):
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig, NodeStatus

        res = _run(BuildArtifactNode(node_id="n1", config=NodeConfig(params={})).execute({}))
        assert res.status == NodeStatus.FAILED
        res2 = _run(
            BuildArtifactNode(node_id="n1", config=NodeConfig(params={"order_no": "ORD-1", "name": "x"})).execute({})
        )
        assert res2.status == NodeStatus.FAILED

    def test_builder_error_propagates_as_failure(self, order_env, tmp_path, monkeypatch):
        ab = _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig, NodeStatus

        def boom(self, cfg):
            raise ab.ArtifactError("dockerfile not found")

        ab.ArtifactBundleBuilder.build = boom
        _client, _auth, order_no, delivery_db = order_env
        res = _run(
            BuildArtifactNode(
                node_id="n1",
                config=NodeConfig(params=_build_inputs(tmp_path) | {"order_no": order_no, "db_path": delivery_db}),
            ).execute({})
        )
        assert res.status == NodeStatus.FAILED
        assert "dockerfile not found" in res.error


class TestBundleSurface:
    def test_no_build_404_and_no_image_key(self, order_env):
        client, auth, order_no, delivery_db = order_env
        detail = client.get(f"/api/delivery/orders/{order_no}", headers=auth).json()
        assert "image" not in detail["artifacts"]
        r = client.get(f"/api/delivery/orders/{order_no}/bundle", headers=auth)
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "bundle_not_built"

    def test_bundle_summary_and_download(self, order_env, tmp_path, monkeypatch):
        _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig

        client, auth, order_no, delivery_db = order_env
        _run(
            BuildArtifactNode(
                node_id="n1",
                config=NodeConfig(params=_build_inputs(tmp_path) | {"order_no": order_no, "db_path": delivery_db}),
            ).execute({})
        )
        r = client.get(f"/api/delivery/orders/{order_no}/bundle", headers=auth)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["manifest_sha256"] == "a" * 64
        assert body["image"] is None
        assert "install_sh" in body["bundle_files"] and "manifest" in body["bundle_files"]
        dl = client.get(f"/api/delivery/orders/{order_no}/bundle/files/install_sh", headers=auth)
        assert dl.status_code == 200
        assert dl.content == b"#!/bin/sh\necho ok\n"
        assert dl.headers["X-Bundle-Sha256"] == hashlib.sha256(dl.content).hexdigest()
        mf = client.get(f"/api/delivery/orders/{order_no}/bundle/files/manifest", headers=auth)
        assert mf.status_code == 200
        assert json.loads(mf.content)["name"] == "demo-widget"

    def test_unknown_key_and_order_404(self, order_env, tmp_path, monkeypatch):
        _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig

        client, auth, order_no, delivery_db = order_env
        _run(
            BuildArtifactNode(
                node_id="n1",
                config=NodeConfig(params=_build_inputs(tmp_path) | {"order_no": order_no, "db_path": delivery_db}),
            ).execute({})
        )
        r = client.get(f"/api/delivery/orders/{order_no}/bundle/files/nope", headers=auth)
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "unknown_file"
        r2 = client.get("/api/delivery/orders/ORD-9999/bundle", headers=auth)
        assert r2.status_code == 404

    def test_tampered_file_409(self, order_env, tmp_path, monkeypatch):
        _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig

        client, auth, order_no, delivery_db = order_env
        _run(
            BuildArtifactNode(
                node_id="n1",
                config=NodeConfig(params=_build_inputs(tmp_path) | {"order_no": order_no, "db_path": delivery_db}),
            ).execute({})
        )
        detail = client.get(f"/api/delivery/orders/{order_no}", headers=auth).json()
        p = detail["artifacts"]["bundle_files"]["install_sh"]["path"]
        with open(p, "a") as f:
            f.write("rm -rf /\n")
        r = client.get(f"/api/delivery/orders/{order_no}/bundle/files/install_sh", headers=auth)
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "integrity_violation"

    def test_invite_gated_download(self, order_env, tmp_path, monkeypatch):
        _stub_builder_module(monkeypatch, tmp_path)
        from fusion_cowork.delivery.nodes import BuildArtifactNode, GenerateInviteNode
        from fusion_cowork.engine.node import NodeConfig

        client, auth, order_no, delivery_db = order_env
        _run(
            BuildArtifactNode(
                node_id="n1",
                config=NodeConfig(params=_build_inputs(tmp_path) | {"order_no": order_no, "db_path": delivery_db}),
            ).execute({})
        )
        inv = _run(
            GenerateInviteNode(
                node_id="n2", config=NodeConfig(params={"order_no": order_no, "db_path": delivery_db})
            ).execute({})
        )
        import re as _re

        token = _re.search(r"token \(valid 72h\): (\S+)\n", inv.data["invite_message"]).group(1)
        dl = client.get(f"/api/delivery/invites/{token}/bundle/files/install_sh", headers=auth)
        assert dl.status_code == 200
        assert dl.content == b"#!/bin/sh\necho ok\n"
        # consume the token -> download dies with it
        client.post(f"/api/delivery/invites/{token}/consume", headers=auth)
        r = client.get(f"/api/delivery/invites/{token}/bundle/files/install_sh", headers=auth)
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "token_unavailable"

    def test_real_builder_roundtrip(self, order_env, tmp_path, monkeypatch):
        # real fusion-executor builder when installed (push=False -> no docker)
        pytest.importorskip("fusion_executor")
        from fusion_cowork.delivery.nodes import BuildArtifactNode
        from fusion_cowork.engine.node import NodeConfig, NodeStatus

        _client, _auth, order_no, delivery_db = order_env
        ctx = tmp_path / "rctx"
        ctx.mkdir()
        (ctx / "install.sh").write_text("#!/bin/sh\necho real\n")
        (ctx / "Dockerfile").write_text("FROM scratch\n")
        res = _run(
            BuildArtifactNode(
                node_id="n1",
                config=NodeConfig(
                    params={
                        "order_no": order_no,
                        "name": "demo-widget",
                        "version": "1.0.0",
                        "build_context": str(ctx),
                        "install_sh": str(ctx / "install.sh"),
                        "out_dir": str(tmp_path / "rout"),
                        "db_path": delivery_db,
                    }
                ),
            ).execute({})
        )
        assert res.status == NodeStatus.SUCCESS
        assert res.data["image"] is None
        assert len(res.data["manifest_sha256"]) == 64


def _run(coro):
    import asyncio

    return asyncio.run(coro)
