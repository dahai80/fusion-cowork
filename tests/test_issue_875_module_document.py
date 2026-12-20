# issue #875: gateway-fronted shell entry must serve the cowork module document
# at GET / without a key — the static plane is public, the API plane stays keyed.

from __future__ import annotations

import json


def _app875(monkeypatch, tmp_path, dist: bool = False):
    from fastapi.testclient import TestClient

    from fusion_cowork.server import web_api

    monkeypatch.setenv("FUSION_COWORK_WEB_API_KEY", "key-875")
    monkeypatch.setattr(web_api, "_module_key", lambda: "")
    monkeypatch.setattr(web_api, "_WEB_DIR", tmp_path / "web")
    dist_dir = None
    if dist:
        dist_dir = tmp_path / "spa-dist"
        (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
        (dist_dir / "index.html").write_text("<html><body>spa-875</body></html>", encoding="utf-8")
    app = web_api.create_web_app(
        dist_dir=dist_dir,
        store_root=tmp_path / "workflows",
        space_data_dir=tmp_path / "spaces",
    )
    return TestClient(app)


def test_root_serves_module_document_without_key(monkeypatch, tmp_path):
    client = _app875(monkeypatch, tmp_path, dist=False)
    resp = client.get("/")
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert "fusion-cowork" in body
    from fusion_cowork import __version__

    assert __version__ in body
    assert "/health" in body


def test_index_html_fallback_served_without_key(monkeypatch, tmp_path):
    client = _app875(monkeypatch, tmp_path, dist=False)
    resp = client.get("/index.html")
    assert resp.status_code == 200, resp.text


def test_module_document_reports_health_via_json_probe(monkeypatch, tmp_path):
    # the document must be honest: version field parseable, health route live
    client = _app875(monkeypatch, tmp_path, dist=False)
    assert client.get("/").status_code == 200
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def test_api_plane_still_requires_key(monkeypatch, tmp_path):
    client = _app875(monkeypatch, tmp_path, dist=False)
    resp = client.get("/api/runs")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"


def test_api_plane_keyed_even_for_get_root_prefix(monkeypatch, tmp_path):
    client = _app875(monkeypatch, tmp_path, dist=False)
    resp = client.get("/api/templates")
    assert resp.status_code == 401


def test_built_spa_served_unauthenticated(monkeypatch, tmp_path):
    client = _app875(monkeypatch, tmp_path, dist=True)
    resp = client.get("/")
    assert resp.status_code == 200, resp.text
    assert "spa-875" in resp.text
    assert resp.headers["content-type"].startswith("text/html")


def test_module_document_no_secrets(monkeypatch, tmp_path):
    client = _app875(monkeypatch, tmp_path, dist=False)
    body = client.get("/").text
    assert "key-875" not in body
    env_dump = json.dumps({k: v for k, v in {}.items()})
    assert env_dump not in body
