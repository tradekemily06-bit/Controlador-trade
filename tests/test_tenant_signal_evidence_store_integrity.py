from __future__ import annotations

import sqlite3

import pytest

from analysis.tenant_signal_evidence_store import TenantSignalEvidenceStore
from security.tenant_context import TenantContext


def _record(store: TenantSignalEvidenceStore) -> None:
    store.record_signal(
        TenantContext("tenant-a", "subject-a"),
        signal_id="signal-1",
        symbol="EURUSD",
        timeframe="5m",
        direction="COMPRA",
        model_version="strategy-v1",
        evidence_score=75.0,
        score_semantics="EVIDENCE_STRENGTH_NOT_WIN_PROBABILITY",
        candle_close_at="2026-11-28T12:00:00Z",
        observed_at="2026-11-28T12:00:02Z",
        valid_until="2026-11-28T12:05:00Z",
        provenance="REAL_MARKET_DATA",
        source_id="mt5-demo",
    )


def test_signal_evidence_rejects_update_and_delete(tmp_path):
    database = tmp_path / "signal-evidence.sqlite3"
    store = TenantSignalEvidenceStore(database)
    _record(store)

    with sqlite3.connect(database) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE tenant_signal_evidence SET evidence_score=1")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM tenant_signal_evidence")


def test_signal_evidence_immutable_guards_are_created_on_legacy_store_open(tmp_path):
    database = tmp_path / "signal-evidence.sqlite3"
    store = TenantSignalEvidenceStore(database)
    _record(store)

    with sqlite3.connect(database) as db:
        triggers = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND tbl_name='tenant_signal_evidence'"
            )
        }

    assert triggers == {
        "trg_tenant_signal_evidence_no_update",
        "trg_tenant_signal_evidence_no_delete",
    }
