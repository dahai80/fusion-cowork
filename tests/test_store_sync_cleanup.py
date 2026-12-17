"""Tests for issue #839: stores GC'd after loop close never crash the worker."""

import asyncio
import gc

from fusion_cowork._db_cleanup import safe_close_sync
from fusion_cowork.delivery.store import OrderStore
from fusion_cowork.demand.store import LeadStore
from fusion_cowork.mailbox.store import FeedbackStore


def _make_and_abandon(store_cls, tmp_path, *args):
    async def go():
        s = store_cls(*args)
        await s.connect()
        return s

    store = asyncio.run(go())
    # asyncio.run closes the loop; dropping the store without close() is the
    # leak pattern that used to crash the aiosqlite worker thread.
    del store
    gc.collect()


class TestStoreSyncFallback:
    def test_lead_store_abandoned_after_loop_close(self, tmp_path):
        _make_and_abandon(LeadStore, tmp_path, str(tmp_path / "demand.db"))

    def test_order_store_abandoned_after_loop_close(self, tmp_path):
        _make_and_abandon(OrderStore, tmp_path, str(tmp_path / "orders.db"))

    def test_mailbox_store_abandoned_after_loop_close(self, tmp_path):
        _make_and_abandon(FeedbackStore, tmp_path, str(tmp_path / "mailbox.db"))

    def test_safe_close_sync_idempotent(self):
        import aiosqlite

        async def go():
            return await aiosqlite.connect(":memory:")

        conn = asyncio.run(go())
        safe_close_sync(conn)
        safe_close_sync(conn)
        assert conn._connection is None
        assert conn._thread.is_alive() is False

    def test_safe_close_sync_none(self):
        safe_close_sync(None)
