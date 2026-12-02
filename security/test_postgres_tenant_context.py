from __future__ import annotations

import threading

import pytest

from security.postgres_tenant_context import (
    BoundPostgresTenantAssertionConnectionFactory,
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

    def fetchone(self):
        return self.connection.tenant_claims

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self):
        pass


class FakeConnection:
    def __init__(self):
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.autocommit = False
        self.tenant_claims = ("shared-news", "news-worker")

    def cursor(self, *args, **kwargs):
        return FakeCursor(self)

    def execute(self, query, params=None):
        cursor = self.cursor()
        cursor.execute(query, params)
        return cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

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

        def other_thread():
            observed.append(current_postgres_tenant_assertion())

        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join()
        assert observed == [None]
    assert current_postgres_tenant_assertion() is None


def test_connection_factory_fails_closed_without_authenticated_request_context():
    factory = PostgresTenantAssertionConnectionFactory(FakeConnection)
    with pytest.raises(RuntimeError, match="outside an authenticated tenant request"):
        factory()


def test_connection_injects_assertion_before_each_statement_and_after_commit():
    raw_connections = []

    def connect():
        connection = FakeConnection()
        raw_connections.append(connection)
        return connection

    factory = PostgresTenantAssertionConnectionFactory(connect)
    with postgres_tenant_assertion_scope("signed.payload"):
        connection = factory()
        cursor = connection.cursor()
        cursor.execute("SELECT * FROM public.ecosystem_records")
        connection.commit()
        connection.execute("SELECT 1")
    statements = raw_connections[0].statements
    assert statements == [
        ("SELECT set_config('app.tenant_assertion', %s, true)", ("signed.payload",)),
        ("SELECT * FROM public.ecosystem_records", None),
        ("SELECT set_config('app.tenant_assertion', %s, true)", ("signed.payload",)),
        ("SELECT 1", None),
    ]


def test_scope_rejects_malformed_assertion():
    with pytest.raises(ValueError):
        with postgres_tenant_assertion_scope("not-a-signed-assertion"):
            pass


def test_connection_factory_rejects_autocommit_and_closes_connection():
    raw_connections = []

    def connect():
        connection = FakeConnection()
        connection.autocommit = True
        raw_connections.append(connection)
        return connection

    factory = PostgresTenantAssertionConnectionFactory(connect)
    with postgres_tenant_assertion_scope("payload.signature"):
        with pytest.raises(RuntimeError, match="autocommit=False"):
            factory()
    assert raw_connections[0].closed is True



def test_bound_service_factory_signs_and_verifies_only_its_configured_identity():
    class Signer:
        def issue(self, *, tenant_id, subject_id):
            assert tenant_id == "shared-news"
            assert subject_id == "news-worker"
            return "payload.signature"

    raw_connections = []

    def connect():
        connection = FakeConnection()
        raw_connections.append(connection)
        return connection

    connect.shared_database = True
    connect.production_durable = True
    connect.backup_restore_verified = True
    scoped = PostgresTenantAssertionConnectionFactory(connect)
    bound = BoundPostgresTenantAssertionConnectionFactory(
        scoped, Signer(), tenant_id="shared-news", subject_id="news-worker"
    )

    connection = bound()
    assert bound.shared_database is True
    assert bound.production_durable is True
    assert bound.backup_restore_verified is True
    assert connection is not None
    assert any(
        "security.current_tenant_id(), security.current_subject_id()" in statement[0]
        for statement in raw_connections[0].statements
    )
    assert "payload.signature" not in repr(bound)
    assert "secret=[REDACTED]" in repr(bound)


def test_bound_service_factory_closes_connection_when_database_identity_does_not_match():
    class Signer:
        def issue(self, *, tenant_id, subject_id):
            return "payload.signature"

    raw_connections = []

    def connect():
        connection = FakeConnection()
        connection.tenant_claims = ("other-tenant", "other-subject")
        raw_connections.append(connection)
        return connection

    connect.shared_database = True
    connect.production_durable = True
    bound = BoundPostgresTenantAssertionConnectionFactory(
        PostgresTenantAssertionConnectionFactory(connect),
        Signer(),
        tenant_id="shared-news",
        subject_id="news-worker",
    )
    with pytest.raises(PermissionError, match="service identity"):
        bound()
    assert raw_connections[0].closed is True
