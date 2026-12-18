import asyncio
import gc
import os
import tempfile
import warnings
import weakref

import aiosqlite
import pytest

from fusion_cowork import config_center as _cc_mod

# issue #187: HITL defaults ON — the suite runs headless overall (deny-fast semantics unchanged);
# HITL-specific test files restore default-ON semantics via monkeypatch.delenv in their own fixtures
os.environ.setdefault("FUSION_COWORK_HITL_PAUSE", "0")

# issue #527: the engine HITL queue uses the kernel HumanGate (persistent JSON queue) — point the
# suite at a temp dir instead of reading/writing the real ~/.fusion-cowork/hitl_gate
os.environ.setdefault("FUSION_COWORK_HITL_GATE_DIR", tempfile.mkdtemp(prefix="fc_hitl_gate_"))

# issue #776: per-run workspaces default ON — pin the suite to OFF so engine tests
# don't litter ~/.fusion-cowork/workspaces; workspace tests delenv to exercise
# default-ON (same pattern as the #187 HITL pin)
os.environ.setdefault("FUSION_COWORK_RUN_WORKSPACE", "0")

# issue #429: CI runs shards via pytest-split — a shard no longer guarantees collecting the test
# files that call import_all_nodes(), so node-registry assertions (72 nodes etc.) need suite-level full registration
from fusion_cowork.nodes import import_all_nodes

import_all_nodes()


@pytest.fixture(autouse=True)
def _isolate_config_center():
    tmp = tempfile.mkdtemp(prefix="fc_cfg_")
    cfg_path = os.path.join(tmp, "config.json")
    orig_file = _cc_mod._CONFIG_FILE
    _cc_mod._CONFIG_FILE = cfg_path
    _cc_mod.ConfigCenter.reset_instance()
    yield
    _cc_mod.ConfigCenter.reset_instance()
    _cc_mod._CONFIG_FILE = orig_file
    try:
        os.unlink(cfg_path)
        os.rmdir(tmp)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _isolate_permission_rules(monkeypatch, tmp_path):
    # issue #266: permission rules persist in ~/.fusion-cowork/permissions.json — create_web_app
    # calls load() at startup and would read real machine rules (e.g. an already-approved
    # shell_exec scope=*), polluting any test that depends on deny semantics. Point the suite at a temp file.
    from fusion_cowork.engine import permission_manager as _pm_mod

    monkeypatch.setattr(_pm_mod, "_PERMISSIONS_FILE", str(tmp_path / "permissions.json"))


@pytest.fixture(autouse=True)
def _isolate_web_state_dir(monkeypatch, tmp_path):
    # Durable HITL (#463) recovery reads ApprovalJournal + RunStateStore from
    # ~/.fusion-cowork/web at app startup — a real machine's stale crashed runs
    # restore pending approvals into every test client (observed: 35 leaked
    # approvals). Redirect the web state dir per test via the env override
    # both stores honor.
    monkeypatch.setenv("FUSION_COWORK_WEB_DIR", str(tmp_path / "webstate"))


# issue #839: aiosqlite connections a test abandons are GC'd after their owning event loop
# already closed; Connection.__del__ + the worker thread then raise "RuntimeError: Event
# loop is closed" and CI shows ##[error] annotations even on green runs (39 annotations
# across the PR #825 Ubuntu shards). Suite-wide hygiene: track every connection opened
# through aiosqlite.connect, and at each test's teardown close the survivors whose owning
# loop is dead (or unbound) on a fresh loop, before their worker thread can hit the dead
# loop. Connections owned by still-running loops are left to their owners.
_AIOSQLITE_TRACKED: list[tuple[weakref.ReferenceType, object | None]] = []
_AIOSQLITE_REAL_CONNECT = aiosqlite.connect
_AIOSQLITE_REAL_WORKER = aiosqlite.core._connection_worker_thread


def _hygiene_worker_thread(tx):
    # aiosqlite's worker crashes as an unhandled thread exception when it
    # delivers a queued future to its dead owning loop: both the result and the
    # exception delivery paths call future.get_loop().call_soon_threadsafe(),
    # which raises "RuntimeError: Event loop is closed" and kills the thread.
    # A loop can die mid-test with ops still queued, so no teardown sweep can
    # prevent this class — silence it at the delivery boundary. Swallowing only
    # the dead-loop RuntimeError keeps every other worker failure visible.
    try:
        _AIOSQLITE_REAL_WORKER(tx)
    except RuntimeError as exc:
        if "Event loop is closed" not in str(exc):
            raise


async def _hygiene_close(conn, timeout: float = 2.0) -> bool:
    # Guard 1: a worker thread that already died (it crashes delivering a queued
    # future to its dead owning loop) can never resolve close()'s futures, and
    # aiosqlite's finally block starts a second await that one-shot wait_for
    # cancellation cannot unstick — waiting on close() would hang forever. Leave
    # those handles to the GC instead of hanging the sweep.
    thread = getattr(conn, "_thread", None)
    if thread is not None and not thread.is_alive():
        return False
    # Guard 2: bound the close attempt ourselves and abandon the task on timeout
    # instead of awaiting it (awaiting a task stuck in close()'s finally would
    # hang the sweep; plain cancel() unsticks the in-flight await).
    try:
        task = asyncio.get_running_loop().create_task(conn.close())
    except Exception:
        return False
    done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        pending.pop().cancel()
        return False
    if task.cancelled():
        return False
    try:
        return task.exception() is None
    except Exception:
        return False


def _aiosqlite_survivors(
    tracked: list[tuple[weakref.ReferenceType, object | None]],
) -> list[object]:
    # A connection needs the finalizer only when its owning loop is gone or unbound and
    # the sqlite handle is still open (_connection is None after a real close()).
    survivors = []
    for ref, loop in tracked:
        conn = ref()
        if conn is None:
            continue
        if getattr(conn, "_connection", None) is None:
            continue
        if loop is not None and not loop.is_closed():
            continue
        survivors.append(conn)
    return survivors


def _aiosqlite_connect_tracked(*args, **kwargs):
    # aiosqlite.connect() returns a Connection object that is BOTH awaitable and
    # an async context manager (async with aiosqlite.connect(...) works without
    # await). The tracker must stay transparent: sync wrapper returning the real
    # Connection. The owning loop is captured best-effort at call time; a call
    # outside a running loop records None and the sweep closes it as unbound.
    conn = _AIOSQLITE_REAL_CONNECT(*args, **kwargs)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    _AIOSQLITE_TRACKED.append((weakref.ref(conn), loop))
    return conn


def _hygiene_sweep() -> int:
    # Close every tracked survivor on a fresh loop; returns the survivor count.
    survivors = _aiosqlite_survivors(_AIOSQLITE_TRACKED)
    _AIOSQLITE_TRACKED.clear()
    if not survivors:
        return 0

    async def _close_all():
        for conn in survivors:
            await _hygiene_close(conn)

    asyncio.run(_close_all())
    gc.collect()
    warnings.warn(
        f"issue #839 hygiene: closed {len(survivors)} abandoned aiosqlite connection(s) at test teardown",
        pytest.PytestWarning,
        stacklevel=1,
    )
    return len(survivors)


@pytest.fixture(autouse=True)
def _hygiene_close_aiosqlite_connections():
    _AIOSQLITE_TRACKED.clear()
    aiosqlite.connect = _aiosqlite_connect_tracked
    aiosqlite.core._connection_worker_thread = _hygiene_worker_thread
    yield
    aiosqlite.core._connection_worker_thread = _AIOSQLITE_REAL_WORKER
    aiosqlite.connect = _AIOSQLITE_REAL_CONNECT
    _hygiene_sweep()
