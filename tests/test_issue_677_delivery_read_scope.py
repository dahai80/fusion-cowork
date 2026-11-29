# issue #677: delivery order reads enter the service credential scope — both the
# identity-service JWT class and the static FUSION_COWORK_SERVICE_KEY may GET the
# order list/detail/bundle/bundle-file surface (storefront delivery card renders
# from it); writes (POST /approve) stay user-key territory. Scope pass shows as
# 404 (unknown order) instead of 403.

import urllib.request
from unittest.mock import patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from fusion_cowork.server import web_api

_STATIC_KEY = "static-user-key-677"
_SVC_KEY = "svc-k-677"


@pytest.fixture(scope="module")
def rsa_keys():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key()
    jwk = pyjwt.algorithms.RSAAlgorithm.to_jwk(pub, as_dict=True)
    jwk["kid"] = "test-kid-677"
    jwk["alg"] = "RS256"
    jwk["use"] = "sig"
    return key, {"keys": [jwk]}


@pytest.fixture
def client(monkeypatch, rsa_keys, tmp_path):
    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", _STATIC_KEY)
    monkeypatch.setenv("FUSION_COWORK_SERVICE_KEY", _SVC_KEY)
    monkeypatch.setenv("FUSION_JWKS_URL", "https://jwks.test/keys")
    monkeypatch.setenv("FUSION_JWT_ISSUER", "https://identity.test")
    monkeypatch.setenv("FUSION_JWT_AUDIENCE", "fusion-cowork")
    from fusion_cowork.auth import jwt as jwt_mod

    monkeypatch.setattr(web_api, "_JWT_VERIFIER", None, raising=False)
    monkeypatch.setattr(web_api, "_JWT_VERIFIER_TRIED", False, raising=False)
    monkeypatch.setattr(jwt_mod, "_DEFAULT_VERIFIER", None, raising=False)

    def _fake_urlopen(url, timeout=None):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                import json

                return json.dumps(rsa_keys[1]).encode()

        return _Resp()

    from fusion_cowork.engine import PermissionLevel, PermissionManager, WorkflowEngine

    pm = PermissionManager(level=PermissionLevel.BYPASS)
    eng = WorkflowEngine(permission_manager=pm, hitl_pause=False)
    app = web_api.create_web_app(
        engine=eng,
        dist_dir=tmp_path / "no-dist",
        store_root=tmp_path / "store",
    )
    with patch.object(urllib.request, "urlopen", _fake_urlopen), TestClient(app) as c:
        yield c
    monkeypatch.setattr(web_api, "_JWT_VERIFIER", None, raising=False)
    monkeypatch.setattr(web_api, "_JWT_VERIFIER_TRIED", False, raising=False)
    monkeypatch.setattr(jwt_mod, "_DEFAULT_VERIFIER", None, raising=False)


def _svc_token(rsa_key):
    import time

    payload = {
        "iss": "https://identity.test",
        "aud": "fusion-cowork",
        "sub": "fsa-site-bff",
        "role": "service",
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
    }
    return pyjwt.encode(payload, rsa_key, algorithm="RS256", headers={"kid": "test-kid-677"})


class TestDeliveryReadScope:
    def test_identity_service_token_order_reads_in_scope(self, client, rsa_keys):
        token = _svc_token(rsa_keys[0])
        h = {"Authorization": f"Bearer {token}"}
        r = client.get("/api/delivery/orders", headers=h)
        assert r.status_code == 200, r.text
        # 404 (unknown order) proves the scope gate passed; 403 would mean out of scope
        r2 = client.get("/api/delivery/orders/ORD-677/bundle", headers=h)
        assert r2.status_code == 404
        assert r2.json()["detail"]["code"] == "not_found"
        r3 = client.get("/api/delivery/orders/ORD-677/bundle/files/install_sh", headers=h)
        assert r3.status_code == 404

    def test_identity_service_token_approve_still_403(self, client, rsa_keys):
        token = _svc_token(rsa_keys[0])
        r = client.post("/api/delivery/orders/ORD-677/approve", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 403

    def test_static_service_key_same_scope(self, client):
        h = {"Authorization": f"Bearer {_SVC_KEY}"}
        assert client.get("/api/delivery/orders", headers=h).status_code == 200
        r2 = client.get("/api/delivery/orders/ORD-677", headers=h)
        assert r2.status_code == 404
        assert r2.json()["detail"]["code"] == "not_found"
        r3 = client.post("/api/delivery/orders/ORD-677/approve", headers=h)
        assert r3.status_code == 403

    def test_user_key_unaffected(self, client):
        h = {"Authorization": f"Bearer {_STATIC_KEY}"}
        assert client.get("/api/delivery/orders", headers=h).status_code == 200
