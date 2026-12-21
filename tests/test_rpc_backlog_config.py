import os
import tempfile

import pytest

from fusion_cowork.server.desk_rpc import DeskRPCServer


@pytest.mark.parametrize(
    ("canonical", "legacy", "expected"),
    [(None, None, 100), ("37", None, 37), (None, "41", 41), ("37", "41", 37)],
)
async def test_rpc_backlog_canonical_env_and_legacy_precedence(monkeypatch, canonical, legacy, expected):
    for name, value in (("FUSION_COWORK_MAX_CONNECTIONS", canonical), ("FUSION_DESK_MAX_CONNECTIONS", legacy)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    rpc = DeskRPCServer(sock_path=os.path.join(tempfile.mkdtemp(prefix="cowork-rpc-"), "s.sock"))
    try:
        await rpc.start()
        assert rpc._server._backlog == expected
    finally:
        await rpc.stop()
