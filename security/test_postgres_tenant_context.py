from __future__ import annotations

import threading

import pytest

from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    current_postgres_tenant_assertion,
    postgres_tenant_assertion_scope,
)


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.calls = []

    def execute(self, query, params=None):
        self.calls.append((query, params))
        self.connection.statements.append((query, params))
        return self

    def executemany(self, query, params):
        self.calls.append((query, params))
        self.connection.statements.append((query, params))
        return self

    def close(self):
        pass


class FakeConnection:
    def __init__(self):
        self.statements = []
        self.closed = False
        self.autocommit = False

    def cursor(self, *args, **kwargs):
        return FakeCursor(self)

    def execute(self, query, params=None):
        cursor = self.cursor()
        cursor.execute(query, params)
        return cursor

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def test_request_scope_is_reset_and_does_not_leak_between_threads():
    assert current_postgres_tenant_assertion() is None
    with postgres_tenant_assertion_scope("payload.signature"):
        assert current_postgres_tenant_assertion() == "payload.signature"
        observed = []
        worker = threading.Thread(target=lambda: observed.append(current_postgres_tenant_assertion()))
        worker.start()
        worker.join()
        assert observed == [None]
    assert current_postgres_tenant_assertion() is None


def test_connection_factory_fails_closed_without_authenticated_request_context():
    factory = PostgresTenantAssertionConnectionFactory(FakeConnection)
    with pytest.raises(RuntimeError, match="outside authenticated request/task"):
        factory()


def test_connection_injects_assertion_before_each_statement():
    raw = []
    def connect():
        connection = FakeConnection()
        raw.append(connection)
        return connection
    factory = PostgresTenantAssertionConnectionFactory(connect)
    with postgres_tenant_assertion_scope("signed.payload"):
        connection = factory()
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        connection.commit()
        connection.execute("SELECT 2")
    assert raw[0].statements == [
        ("SELECT set_config('app.tenant_assertion', %s, true)", ("signed.payload",)),
        ("SELECT 1", None),
        ("SELECT set_config('app.tenant_assertion', %s, true)", ("signed.payload",)),
        ("SELECT 2", None),
    ]


def test_scope_rejects_malformed_assertion():
    with pytest.raises(ValueError):
        with postgres_tenant_assertion_scope("not-a-signed-assertion"):
            pass


def test_connection_factory_rejects_autocommit_and_closes_connection():
    raw = []
    def connect():
        connection = FakeConnection()
        connection.autocommit = True
        raw.append(connection)
        return connection
    factory = PostgresTenantAssertionConnectionFactory(connect)
    with postgres_tenant_assertion_scope("payload.signature"):
        with pytest.raises(RuntimeError, match="autocommit=False"):
            factory()
    assert raw[0].closed is True
