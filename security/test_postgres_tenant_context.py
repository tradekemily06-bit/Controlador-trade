from __future__ import annotations

import threading

import pytest

from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    current_postgres_tenant_assertion,
    postgres_tenant_assertion_scope,
    postgres_tenant_task_scope,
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
        if self.calls and "FROM pg_roles r" in self.calls[-1][0]:
            required_group = self.calls[-1][1][0]
            forbidden = bool(
                self.connection.role_groups.intersection({
                    "controlador_app" if required_group == "controlador_worker" else "controlador_worker",
                    "controlador_identity_reader",
                    "controlador_tenant_admin",
                    "controlador_audit_reader",
                    "controlador_calendar_ingester",
                    "controlador_rls_verifier",
                    "pg_read_all_data",
                    "pg_write_all_data",
                })
            )
            return (
                False,
                False,
                required_group in self.connection.role_groups,
                forbidden,
                False,
                False,
            )
        return None

    def close(self):
        pass


class FakeConnection:
    def __init__(self):
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.autocommit = False
        self.role_groups = {"controlador_app"}
        self.role_validation_result = None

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
    statements = [
        item for item in raw_connections[0].statements
        if "FROM pg_roles r" not in item[0]
    ]
    assert statements == [
        ("SELECT set_config('app.tenant_assertion', %s, true)", ("signed.payload",)),
        ("SELECT * FROM public.ecosystem_records", None),
        ("SELECT set_config('app.tenant_assertion', %s, true)", ("signed.payload",)),
        ("SELECT 1", None),
    ]


def test_connection_factory_rejects_superuser_bypass_and_wrong_role_membership():
    raw_connections = []

    def connect():
        connection = FakeConnection()
        connection.role_groups = {"controlador_app", "controlador_tenant_admin"}
        raw_connections.append(connection)
        return connection

    factory = PostgresTenantAssertionConnectionFactory(connect)
    with postgres_tenant_assertion_scope("payload.signature"):
        with pytest.raises(RuntimeError, match="restricted member"):
            factory()
    assert raw_connections[0].closed is True


def test_worker_connection_factory_requires_worker_group_not_app_group():
    raw_connections = []

    def connect():
        connection = FakeConnection()
        connection.role_groups = {"controlador_worker"}
        raw_connections.append(connection)
        return connection

    factory = PostgresTenantAssertionConnectionFactory(
        connect,
        required_group="controlador_worker",
    )
    with postgres_tenant_assertion_scope("payload.signature"):
        connection = factory()
        connection.close()
    assert raw_connections[0].closed is True


def test_worker_task_scope_issues_assertion_from_verified_tenant_context():
    from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
    from security.tenant_context import TenantContext

    signer = PostgresTenantAssertionSigner(
        key_id="worker-test",
        secret=b"w" * 32,
        audience="controlador-postgres-rls",
        issuer="https://identity.example",
    )
    context = TenantContext("tenant-worker", "subject-7")
    assert current_postgres_tenant_assertion() is None
    with postgres_tenant_task_scope(signer, context) as assertion:
        current = current_postgres_tenant_assertion()
        assert isinstance(current, str) and current.count(".") == 1
        assert "tenant-worker" not in assertion
        assert "subject-7" not in assertion
    assert current_postgres_tenant_assertion() is None


def test_worker_scope_refreshes_signed_assertion_before_each_statement():
    from security.postgres_tenant_context import postgres_tenant_task_scope
    from security.tenant_context import TenantContext

    class CountingSigner:
        def __init__(self):
            self.calls = 0

        def issue(self, *, tenant_id, subject_id):
            self.calls += 1
            return f"assertion-{self.calls}.deadbeef"

    raw_connections = []

    def connect():
        connection = FakeConnection()
        raw_connections.append(connection)
        return connection

    signer = CountingSigner()
    factory = PostgresTenantAssertionConnectionFactory(connect)
    with postgres_tenant_task_scope(signer, TenantContext("tenant-worker", "subject-1")):
        connection = factory()
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        cursor.execute("SELECT 2")
        cursor.executemany("INSERT INTO example VALUES (%s)", [(1,), (2,)])

    injections = [
        params[0]
        for query, params in raw_connections[0].statements
        if query.startswith("SELECT set_config")
    ]
    assert injections == [
        "assertion-2.deadbeef",
        "assertion-3.deadbeef",
        "assertion-4.deadbeef",
    ]
    assert signer.calls == 4


def test_worker_task_scope_rejects_unverified_context_shapes():
    from security.postgres_tenant_assertion import PostgresTenantAssertionSigner

    signer = PostgresTenantAssertionSigner(
        key_id="worker-test",
        secret=b"w" * 32,
        audience="controlador-postgres-rls",
        issuer="https://identity.example",
    )
    with pytest.raises(TypeError, match="verified TenantContext"):
        with postgres_tenant_task_scope(signer, {"tenant_id": "tenant-a", "subject_id": "user-a"}):
            pass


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
