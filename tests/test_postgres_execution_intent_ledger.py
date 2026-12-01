from __future__ import annotations

import pytest

from saas.contracts import SaaSRole, TenantContext
from execution.postgres_intent_ledger import IntentState, PostgresExecutionIntentLedger


class Cursor:
    def __init__(self, *, rows=None, row=None, rowcount=1):
        self.rows = list(rows or [])
        self.row = row
        self.rowcount = rowcount
        self.calls = []

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def execute(self, sql, params=()): self.calls.append((" ".join(sql.split()), params))
    def fetchone(self): return self.row if self.row is not None else (self.rows.pop(0) if self.rows else None)
    def fetchall(self): return self.rows


class Connection:
    def __init__(self, cursor): self._cursor = cursor
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self): return self._cursor


def context(tenant="tenant-a"):
    return TenantContext(subject_id="service", tenant_id=tenant, role=SaaSRole.ADMIN)


def ledger(cursor):
    return PostgresExecutionIntentLedger(
        "postgresql://test",
        connect_factory=lambda _: Connection(cursor),
    )


def test_reserve_is_tenant_scoped_and_creates_audit_event():
    cursor = Cursor(row=("request-1", "key-1", "a" * 64, "broker-demo", "RESERVED", None))
    record = ledger(cursor).reserve(
        context(), request_id="request-1", idempotency_key="key-1",
        payload_sha256="a" * 64, provider="broker-demo",
    )
    assert record.state is IntentState.RESERVED
    assert cursor.calls[0][1] == ("tenant-a",)
    assert "ON CONFLICT (tenant_id, idempotency_key) DO NOTHING" in cursor.calls[1][0]
    assert "execution_intent_events" in cursor.calls[2][0]


def test_reusing_idempotency_key_for_different_payload_is_rejected():
    cursor = Cursor(rows=[("request-old", "key-1", "b" * 64, "broker-demo", "RESERVED", None)])
    with pytest.raises(ValueError, match="different payload"):
        ledger(cursor).reserve(
            context(), request_id="request-new", idempotency_key="key-1",
            payload_sha256="a" * 64, provider="broker-demo",
        )


def test_unknown_must_be_explicitly_reconciled_and_needs_external_id_when_executed():
    cursor = Cursor(row=("request-1", "key-1", "a" * 64, "broker-demo", "UNKNOWN", None))
    store = ledger(cursor)
    with pytest.raises(ValueError, match="requires external_id"):
        store.transition(context(), request_id="request-1", target=IntentState.RECONCILED_EXECUTED)
    assert cursor.calls == []


def test_transition_uses_compare_and_set_and_appends_audit_event():
    cursor = Cursor(row=("request-1", "key-1", "a" * 64, "broker-demo", "RESERVED", None))
    record = ledger(cursor).transition(
        context(), request_id="request-1", target=IntentState.UNKNOWN,
        details={"reason_code": "TIMEOUT"},
    )
    assert record.state is IntentState.UNKNOWN
    assert "FOR UPDATE" in cursor.calls[1][0]
    assert "WHERE tenant_id = %s AND request_id = %s AND state = %s" in cursor.calls[2][0]
    assert "execution_intent_events" in cursor.calls[3][0]


def test_cross_tenant_context_is_used_for_all_reads():
    cursor = Cursor(row=None)
    assert ledger(cursor).get(context("tenant-b"), request_id="request-1") is None
    assert cursor.calls[0][1] == ("tenant-b",)
    assert cursor.calls[1][1] == ("tenant-b", "request-1")


def test_invalid_sha_and_missing_context_fail_before_database_access():
    cursor = Cursor()
    store = ledger(cursor)
    with pytest.raises(ValueError, match="SHA-256"):
        store.reserve(
            context(), request_id="request-1", idempotency_key="key-1",
            payload_sha256="bad", provider="broker-demo",
        )
    with pytest.raises(PermissionError):
        store.get("tenant-a", request_id="request-1")
    assert cursor.calls == []
