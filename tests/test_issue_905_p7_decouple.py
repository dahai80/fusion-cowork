# Issue #905 (P7 decouple) — contract tests for the correlation/capability path.
# Anti-drift pattern (same as the gateway leg): the execution.* surface must ride
# only the documented UDS JSON-RPC verb contract; no factory-ai storage internals
# (local tables, file layouts, direct HTTP) may leak into cowork code. The
# "factory-ai" string is allowed ONLY as the provenance label for records ingested
# through execution.capability and in contract comments.

from pathlib import Path

import pytest

from fusion_cowork.server.correlation import CorrelationRegistry
from fusion_cowork.server.correlation_rpc import VerifiedCapabilityStore, install_execution_handlers

CORRELATION_FILES = [
    Path("fusion_cowork/server/correlation.py"),
    Path("fusion_cowork/server/correlation_rpc.py"),
    Path("fusion_cowork/server/execution_gate.py"),
]

FORBIDDEN_STORAGE_MARKERS = ("sqlite3", "aiosqlite", "psycopg", "asyncpg", "httpx.get", "requests.get")

DOCUMENTED_EXECUTION_VERBS = {
    "execution.start",
    "execution.lookup",
    "execution.cancel",
    "execution.capability",
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def test_correlation_path_has_no_factory_ai_storage_references():
    for rel in CORRELATION_FILES:
        text = (_repo_root() / rel).read_text(encoding="utf-8")
        lowered = text.lower()
        for marker in FORBIDDEN_STORAGE_MARKERS:
            assert marker not in lowered, f"{rel} references {marker} — factory-ai storage internals leaked"
        for line in text.splitlines():
            if "factory-ai" in line and not line.lstrip().startswith("#") and '"factory-ai"' not in line:
                pytest.fail(f"{rel}: bare factory-ai reference outside comment/provenance-label: {line.strip()}")


def test_capability_store_is_cowork_owned_local_only(tmp_path):
    store = VerifiedCapabilityStore(path=tmp_path / "caps.json")
    store.record("cowork", "cap-h-1", "2026-12-26T00:00:00Z")
    store.record("other-executor", "cap-h-2", "2026-12-26T00:00:01Z", source="manual")
    assert store.is_verified("cowork")
    assert not store.is_verified("unknown")
    assert {c["executor"] for c in store.list()} == {"cowork", "other-executor"}
    created = sorted(p.name for p in tmp_path.iterdir())
    assert created == ["caps.json"], f"capability store touched foreign paths: {created}"


def test_execution_verb_set_matches_documented_contract(tmp_path):
    from fusion_cowork.server.desk_rpc import DeskRPCServer

    rpc = DeskRPCServer()
    store = VerifiedCapabilityStore(path=tmp_path / "caps.json")
    registry = CorrelationRegistry(path=tmp_path / "correlation.json")
    install_execution_handlers(rpc, registry=registry, capability_store=store)
    installed = {k for k in rpc._handlers if k.startswith("execution.")}
    assert installed == DOCUMENTED_EXECUTION_VERBS, "execution.* verb set drifted from the documented contract"


def test_capability_record_source_label_is_documented_provenance(tmp_path):
    store = VerifiedCapabilityStore(path=tmp_path / "caps.json")
    default = store.record("cowork", "cap-h-1", "2026-12-26T00:00:00Z")
    assert default["source"] == "factory-ai"
    explicit = store.record("worker", "cap-h-2", "2026-12-26T00:00:01Z", source="operator")
    assert explicit["source"] == "operator"
