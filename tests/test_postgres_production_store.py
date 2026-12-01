from __future__ import annotations

import json

import pytest

from storage.postgres_production_store import PostgresProductionStore


class FakeCursor:
    def __init__(self, *, one=None, many=None):
        self.one = one
        self.many = many
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=()):
        self.calls.append((" ".join(query.split()), params))

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many or []


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self._cursor


def make_store(cursor):
    connections = []

    def connect(_dsn):
        connection = FakeConnection(cursor)
        connections.append(connection)
        return connection

    return PostgresProductionStore("postgresql://test.invalid/db", connect_factory=connect), connections


def test_save_sets_transaction_local_tenant_and_uses_tenant_composite_key():
    cursor = FakeCursor()
    store, connections = make_store(cursor)

    store.save({"decision_id": "d-1", "signal": "AGUARDAR"}, tenant_id="tenant-a")

    assert len(connections) == 1
    assert cursor.calls[0][0].startswith("SELECT set_config('app.tenant_id'")
    assert cursor.calls[0][1] == ("tenant-a",)
    assert "ON CONFLICT (tenant_id, record_id)" in cursor.calls[1][0]
    assert cursor.calls[1][1][0:2] == ("tenant-a", "d-1")
    assert json.loads(cursor.calls[1][1][2]) == {"decision_id": "d-1", "signal": "AGUARDAR"}


def test_load_is_scoped_to_tenant_and_record_id():
    cursor = FakeCursor(one=('{"decision_id":"d-1","signal":"COMPRA"}',))
    store, _ = make_store(cursor)

    result = store.load("d-1", tenant_id="tenant-a")

    assert result == {"decision_id": "d-1", "signal": "COMPRA"}
    assert cursor.calls[0][1] == ("tenant-a",)
    assert cursor.calls[1][1] == ("tenant-a", "d-1")
    assert "WHERE tenant_id = %s AND record_id = %s" in cursor.calls[1][0]


def test_list_is_scoped_and_limit_is_bounded():
    cursor = FakeCursor(many=[('{"record_id":"r-1"}',), ('{"record_id":"r-2"}',)])
    store, _ = make_store(cursor)

    result = store.list(tenant_id="tenant-b", limit=2)

    assert result == [{"record_id": "r-1"}, {"record_id": "r-2"}]
    assert cursor.calls[0][1] == ("tenant-b",)
    assert cursor.calls[1][1] == ("tenant-b", 2)
    assert "WHERE tenant_id = %s" in cursor.calls[1][0]


@pytest.mark.parametrize("tenant_id", ["", "   ", None])
def test_tenant_is_mandatory(tenant_id):
    store, connections = make_store(FakeCursor())

    with pytest.raises(ValueError, match="tenant_id is required"):
        store.load("d-1", tenant_id=tenant_id)

    assert connections == []


def test_record_id_is_mandatory_and_nan_is_rejected():
    store, connections = make_store(FakeCursor())

    with pytest.raises(ValueError, match="record_id is required"):
        store.save({"signal": "AGUARDAR"}, tenant_id="tenant-a")
    with pytest.raises(ValueError, match="valid JSON"):
        store.save({"record_id": "r-1", "score": float("nan")}, tenant_id="tenant-a")

    assert connections == []


@pytest.mark.parametrize("limit", [0, -1, 1001, True, 1.5])
def test_list_rejects_unbounded_or_invalid_limits(limit):
    store, connections = make_store(FakeCursor())

    with pytest.raises(ValueError, match="limit must be between"):
        store.list(tenant_id="tenant-a", limit=limit)

    assert connections == []
