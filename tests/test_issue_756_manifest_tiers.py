# issue #756: manifest pages adopt the shell three-tier entry model (fusion-web-shell#213) —
# data-only: every page carries `tier` ("primary" | "settings"); primary pages carry a
# `landmark` group label and the first primary page in manifest order is the landmark's
# default route. Sidebar collapses 23 flat rows to 6 landmarks; settings pages stay
# reachable via the shell palette (hidden != gone).

import json
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MANIFEST = WEB_DIR / "manifest.json"

EXPECTED_LANDMARK_ORDER = ["Home", "Build", "Run · Delegate", "Results", "Spaces", "Govern"]
EXPECTED_DEFAULTS = {
    "Home": "/home",
    "Build": "/workflows",
    "Run · Delegate": "/delegate",
    "Results": "/runs",
    "Spaces": "/spaces",
    "Govern": "/admin",
}


def _pages():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["pages"]


def test_every_page_has_tier():
    pages = _pages()
    assert len(pages) == 23
    for p in pages:
        assert p["tier"] in ("primary", "settings"), p["route"]


def test_primary_pages_have_landmark_settings_do_not():
    primary = [p for p in _pages() if p["tier"] == "primary"]
    settings = [p for p in _pages() if p["tier"] == "settings"]
    # issue #757: /capabilities promoted settings → primary under the Spaces landmark
    assert len(primary) == 18
    assert len(settings) == 5
    for p in primary:
        assert p.get("landmark"), p["route"]
    for p in settings:
        assert "landmark" not in p, p["route"]


def test_capabilities_is_spaces_tab():
    # issue #757: naming merge — Capabilities is the canonical name and surfaces as a Spaces landmark tab
    pages = _pages()
    caps = next(p for p in pages if p["route"] == "/capabilities")
    assert caps["tier"] == "primary"
    assert caps["landmark"] == "Spaces"
    assert caps["title_en"] == "Capabilities"
    spaces_pages = [p["route"] for p in pages if p.get("landmark") == "Spaces"]
    assert spaces_pages[0] == "/spaces"  # default route unchanged
    assert spaces_pages == ["/spaces", "/team", "/capabilities"]


def test_landmark_defaults_follow_manifest_order():
    pages = _pages()
    seen = []
    defaults = {}
    for p in pages:
        if p["tier"] != "primary":
            continue
        lm = p["landmark"]
        if lm not in seen:
            seen.append(lm)
            defaults[lm] = p["route"]
    assert seen == EXPECTED_LANDMARK_ORDER
    assert defaults == EXPECTED_DEFAULTS


def test_routes_and_titles_untouched():
    pages = _pages()
    routes = [p["route"] for p in pages]
    assert routes[0] == "/home" and len(routes) == len(set(routes))
    for p in pages:
        assert p.get("title") and p.get("title_en"), p["route"]
