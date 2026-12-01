from __future__ import annotations

import pytest

from security.postgres_tenant_assertion_connection import (
    PostgresTenantAssertionConnectionFactory,
)
from security.postgres_tenant_context import (
    current_postgres_tenant_assertion,
    postgres_tenant_assertion_scope,
)


class FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, query, params=None):
        self.log.append((query, params))
        return self

    def executemany(self, query, params):
        self.log.append((query, params))
        return self


class FakeConnection:
    def __init__(self, *, autocommit=False):
        self.autocommit = autocommit
        self.log = []
        self.closed = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class Factory:
    shared_database = True
    production_durable = False

    def __init__(self, *, autocommit=False):
        self.connection = FakeConnection(autocommit=autocommit)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.connection


def test_scoped_factory_fails_closed_without_request_or_worker_assertion():
    base = Factory()
    factory = PostgresTenantAssertionConnectionFactory(base)
    with pytest.raises(RuntimeError, match="outside an authenticated"):
        factory()
    assert base.calls == 0


def test_scoped_cursor_reinjects_assertion_before_every_statement_and_after_commit():
    base = Factory()
    factory = PostgresTenantAssertionConnectionFactory(base)
    assertion = "signed.payload"
    with postgres_tenant_assertion_scope(assertion):
        connection = factory()
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        connection.commit()
        cursor.execute("SELECT 2")
    assert base.connection.log == [
        ("SELECT set_config('app.tenant_assertion', %s, true)", (assertion,)),
        ("SELECT 1", None),
        ("SELECT set_config('app.tenant_assertion', %s, true)", (assertion,)),
        ("SELECT 2", None),
    ]
    assert current_postgres_tenant_assertion() is None


def test_scoped_factory_rejects_autocommit_and_closes_connection():
    base = Factory(autocommit=True)
    factory = PostgresTenantAssertionConnectionFactory(base)
    with postgres_tenant_assertion_scope("signed.payload"):
        with pytest.raises(RuntimeError, match="autocommit=False"):
            factory()
    assert base.connection.closed is True


def test_request_context_is_reset_after_exception():
    with pytest.raises(ValueError):
        with postgres_tenant_assertion_scope("signed.payload"):
            assert current_postgres_tenant_assertion() == "signed.payload"
            raise ValueError("request failed")
    assert current_postgres_tenant_assertion() is None
