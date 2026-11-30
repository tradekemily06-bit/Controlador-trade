from __future__ import annotations

import pytest

from analysis.tenant_timeframe_cycle_store import TenantTimeframeCycleStore
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext


def _context(tenant: str = "tenant-a", subject: str = "subject-a") -> TenantContext:
    return TenantContext(tenant_id=tenant, subject_id=subject)


def _record(store: TenantTimeframeCycleStore, context: TenantContext, *, signal: str = "COMPRA"):
    return store.record_cycle(
        context,
        source_id="ctrader:connection-a",
        symbol="eurusd",
        timeframe="M5",
        candle_at="2026-11-30T14:00:00Z",
        observed_at="2026-11-30T14:00:02Z",
        result={"signal": signal, "score": 78.5, "status": "ANALYZED"},
    )


def test_cycle_is_persisted_and_idempotent(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    store = TenantTimeframeCycleStore(storage)

    first = _record(store, _context())
    second = _record(store, _context())

    assert first["status"] == "RECORDED"
    assert second == {"cycle_id": first["cycle_id"], "status": "ALREADY_RECORDED"}
    rows = store.list_cycles(
        _context(), source_id="ctrader:connection-a",
        symbol="EURUSD", timeframe="5m",
    )
    assert len(rows) == 1
    assert rows[0]["result"]["signal"] == "COMPRA"
    assert rows[0]["execution_authorized"] is False


def test_cycle_history_isolated_by_tenant_and_subject(tmp_path):
    store = TenantTimeframeCycleStore(SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3"))
    _record(store, _context("tenant-a", "subject-a"))
    _record(store, _context("tenant-b", "subject-a"))
    _record(store, _context("tenant-a", "subject-b"))

    assert len(store.list_cycles(
        _context("tenant-a", "subject-a"), source_id="ctrader:connection-a",
        symbol="EURUSD", timeframe="5m",
    )) == 1
    assert store.list_cycles(
        _context("tenant-c", "subject-a"), source_id="ctrader:connection-a",
        symbol="EURUSD", timeframe="5m",
    ) == []


def test_same_candle_with_conflicting_evidence_fails_closed(tmp_path):
    store = TenantTimeframeCycleStore(SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3"))
    _record(store, _context())
    with pytest.raises(ValueError, match="conflicting immutable"):
        _record(store, _context(), signal="VENDA")


def test_cycle_rejects_naive_timestamps_and_non_json_values(tmp_path):
    store = TenantTimeframeCycleStore(SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3"))
    with pytest.raises(ValueError, match="timezone"):
        store.record_cycle(
            _context(), source_id="source", symbol="EURUSD", timeframe="5m",
            candle_at="2026-11-30T14:00:00",
            observed_at="2026-11-30T14:00:02Z", result={"signal": "COMPRA"},
        )
    with pytest.raises(ValueError):
        store.record_cycle(
            _context(), source_id="source", symbol="EURUSD", timeframe="5m",
            candle_at="2026-11-30T14:00:00Z",
            observed_at="2026-11-30T14:00:02Z", result={"score": float("nan")},
        )

def test_idempotency_survives_history_index_trimming(tmp_path):
    store = TenantTimeframeCycleStore(SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3"))
    store.MAX_HISTORY_PER_STREAM = 1
    first = _record(store, _context())
    store.record_cycle(
        _context(), source_id="ctrader:connection-a", symbol="EURUSD",
        timeframe="5m", candle_at="2026-11-30T14:05:00Z",
        observed_at="2026-11-30T14:05:02Z",
        result={"signal": "VENDA", "score": 81.0},
    )
    repeated = _record(store, _context())
    assert repeated == {"cycle_id": first["cycle_id"], "status": "ALREADY_RECORDED"}
