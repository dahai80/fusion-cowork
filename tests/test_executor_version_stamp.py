"""Executor version stamp tests — issue #816."""

from __future__ import annotations

import pytest

from fusion_cowork.engine.effect_journal import EffectJournal, EffectReceipts


@pytest.fixture
def journal(tmp_path):
    instance = EffectJournal(tmp_path / "effect_journal.db")
    try:
        yield instance
    finally:
        instance.close()


class TestExecutorVersionStamp:
    def test_unversioned_receipt_matches_any_version(self, journal):
        journal.commit("run1", "node1", "effect1")
        assert journal.committed("run1", "node1", "effect1")
        assert journal.committed("run1", "node1", "effect1", executor_version="v1")
        assert journal.committed("run1", "node1", "effect1", executor_version="v2")
        assert journal.committed("run1", "node1", "effect1", executor_version="v3")

    def test_versioned_receipt_matches_only_same_version(self, journal):
        journal.commit("run1", "node1", "effect1", executor_version="v1")
        assert journal.committed("run1", "node1", "effect1", executor_version="v1")
        assert not journal.committed("run1", "node1", "effect1", executor_version="v2")
        assert not journal.committed("run1", "node1", "effect1", executor_version="v3")

    def test_versioned_receipt_unversioned_lookup_always_matches(self, journal):
        journal.commit("run1", "node1", "effect1", executor_version="v1")
        assert journal.committed("run1", "node1", "effect1")

    def test_missing_receipt_never_committed(self, journal):
        assert not journal.committed("run1", "node1", "effect1", executor_version="v1")
        assert not journal.committed("run1", "node1", "effect1")

    def test_receipts_view_passes_version(self, journal):
        receipts = EffectReceipts(journal, "run1", "node1", executor_version="v1")
        receipts.commit("effect1")
        assert not receipts.pending("effect1")
        # different version sees it as pending
        receipts_v2 = EffectReceipts(journal, "run1", "node1", executor_version="v2")
        assert receipts_v2.pending("effect1")

    def test_receipts_view_default_unversioned(self, journal):
        receipts = EffectReceipts(journal, "run1", "node1")
        receipts.commit("effect1")
        assert not receipts.pending("effect1")
        # any version sees unversioned receipt as committed
        receipts_v1 = EffectReceipts(journal, "run1", "node1", executor_version="v1")
        assert not receipts_v1.pending("effect1")

    def test_duplicate_commit_ignored(self, journal):
        assert journal.commit("run1", "node1", "effect1", executor_version="v1")
        assert not journal.commit("run1", "node1", "effect1", executor_version="v2")
        # original version still committed
        assert journal.committed("run1", "node1", "effect1", executor_version="v1")
        assert not journal.committed("run1", "node1", "effect1", executor_version="v2")
