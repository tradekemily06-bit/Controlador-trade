from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator


_current_assertion: ContextVar[str | None] = ContextVar(
    "controlador_postgres_tenant_assertion", default=None
)
_worker_data_scope: ContextVar[bool] = ContextVar(
    "controlador_postgres_worker_data_scope", default=False
)


@contextmanager
def postgres_worker_data_connection_scope() -> Iterator[None]:
    """Select the restricted worker-data login for this task/thread only."""
    token = _worker_data_scope.set(True)
    try:
        yield
    finally:
        _worker_data_scope.reset(token)


def current_postgres_worker_data_scope() -> bool:
    return _worker_data_scope.get()


def current_postgres_tenant_assertion() -> str | None:
    """Return the assertion bound to the current request/task, never a global value."""
    return _current_assertion.get()


@contextmanager
def postgres_tenant_assertion_scope(assertion: str) -> Iterator[None]:
    if not isinstance(assertion, str) or not assertion or len(assertion) > 8192:
        raise ValueError("a valid signed PostgreSQL tenant assertion is required")
    if assertion.count(".") != 1:
        raise ValueError("malformed signed PostgreSQL tenant assertion")
    token = _current_assertion.set(assertion)
    try:
        yield
    finally:
        _current_assertion.reset(token)


class _ScopedCursor:
    def __init__(self, connection: "_ScopedConnection", cursor: Any) -> None:
        self._connection = connection
        self._cursor = cursor

    def execute(self, query: str, params: Any = None) -> Any:
        self._cursor.execute(
            "SELECT set_config('app.tenant_assertion', %s, true)",
            (self._connection.assertion,),
        )
        if params is None:
            return self._cursor.execute(query)
        return self._cursor.execute(query, params)

    def executemany(self, query: str, params_seq: Any) -> Any:
        self._cursor.execute(
            "SELECT set_config('app.tenant_assertion', %s, true)",
            (self._connection.assertion,),
        )
        return self._cursor.executemany(query, params_seq)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __enter__(self) -> "_ScopedCursor":
        self._cursor.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> Any:
        return self._cursor.__exit__(exc_type, exc, tb)


class _ScopedConnection:
    def __init__(self, connection: Any, assertion: str) -> None:
        self._connection = connection
        self.assertion = assertion

    def cursor(self, *args: Any, **kwargs: Any) -> _ScopedCursor:
        return _ScopedCursor(self, self._connection.cursor(*args, **kwargs))

    def execute(self, query: str, params: Any = None) -> _ScopedCursor:
        cursor = self.cursor()
        cursor.execute(query, params)
        return cursor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def __enter__(self) -> "_ScopedConnection":
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> Any:
        return self._connection.__exit__(exc_type, exc, tb)


class PostgresTenantAssertionConnectionFactory:
    """Request-scoped wrapper for a normal PostgreSQL connection factory.

    Use only for tenant-owned application storage. Keep the unwrapped factory
    separately for narrowly privileged membership administration and migrations.
    The assertion is injected transaction-locally before every cursor statement,
    so commit/rollback cannot accidentally carry it into a later transaction.
    """

    def __init__(self, connection_factory: Any) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        self._connection_factory = connection_factory
        self.shared_database = getattr(connection_factory, "shared_database", False)

    @property
    def production_durable(self) -> bool:
        # The underlying environment factory re-verifies its signed manifest
        # on every read; do not freeze an attestation that may later expire.
        return getattr(self._connection_factory, "production_durable", False) is True

    @property
    def backup_restore_verified(self) -> bool:
        return getattr(self._connection_factory, "backup_restore_verified", False) is True

    @property
    def backup_restore_attestation(self):
        return getattr(self._connection_factory, "backup_restore_attestation", None)

    @property
    def backup_restore_public_keys(self):
        return getattr(self._connection_factory, "backup_restore_public_keys", {})

    def consume_backup_restore_attestation(self, verified) -> bool:
        consume = getattr(self._connection_factory, "consume_backup_restore_attestation", None)
        if not callable(consume):
            raise RuntimeError("underlying PostgreSQL provider has no persistent anti-replay registry")
        return consume(verified)

    def __call__(self) -> _ScopedConnection:
        assertion = current_postgres_tenant_assertion()
        if assertion is None:
            raise RuntimeError(
                "tenant-scoped PostgreSQL connection requested outside an authenticated tenant request"
            )
        connection = self._connection_factory()
        if getattr(connection, "autocommit", False) is True:
            try:
                connection.close()
            finally:
                raise RuntimeError(
                    "tenant-scoped PostgreSQL connections must use explicit transactions (autocommit=False)"
                )
        return _ScopedConnection(connection, assertion)

    def __repr__(self) -> str:
        return (
            "PostgresTenantAssertionConnectionFactory("
            f"shared_database={self.shared_database!r}, "
            "request_scoped=True)"
        )



class BoundPostgresTenantAssertionConnectionFactory:
    """Bind a background service to one explicit tenant identity.

    This is for public, service-owned data ingestion (for example shared market
    news), not for impersonating request users. The identity and signing key
    must be provisioned by an operator and remain separate from user claims.
    """

    def __init__(
        self,
        connection_factory: Any,
        signer: Any,
        *,
        tenant_id: str,
        subject_id: str,
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        if not callable(getattr(signer, "issue", None)):
            raise TypeError("a tenant assertion signer is required")
        # Validate the configured service identity before the worker starts.
        signer.issue(tenant_id=tenant_id, subject_id=subject_id)
        self._connection_factory = connection_factory
        self._signer = signer
        self.tenant_id = tenant_id
        self.subject_id = subject_id
        self.shared_database = getattr(connection_factory, "shared_database", False)
        self.schema_migrations_allowed = False

    @property
    def production_durable(self) -> bool:
        return getattr(self._connection_factory, "production_durable", False) is True

    @property
    def backup_restore_verified(self) -> bool:
        return getattr(self._connection_factory, "backup_restore_verified", False) is True

    @property
    def backup_restore_attestation(self):
        return getattr(self._connection_factory, "backup_restore_attestation", None)

    @property
    def backup_restore_public_keys(self):
        return getattr(self._connection_factory, "backup_restore_public_keys", {})

    def consume_backup_restore_attestation(self, verified: Any) -> bool:
        consume = getattr(
            self._connection_factory, "consume_backup_restore_attestation", None
        )
        if not callable(consume):
            raise RuntimeError(
                "underlying PostgreSQL provider has no persistent anti-replay registry"
            )
        return consume(verified)

    def __call__(self) -> Any:
        assertion = self._signer.issue(
            tenant_id=self.tenant_id, subject_id=self.subject_id
        )
        with postgres_tenant_assertion_scope(assertion):
            connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT security.current_tenant_id(), security.current_subject_id()"
                )
                row = cursor.fetchone()
            if row is None or (row[0], row[1]) != (self.tenant_id, self.subject_id):
                raise PermissionError(
                    "database did not verify the configured shared service identity"
                )
            return connection
        except Exception:
            try:
                connection.close()
            finally:
                raise

    def __repr__(self) -> str:
        return (
            "BoundPostgresTenantAssertionConnectionFactory("
            f"shared_database={self.shared_database!r}, "
            "service_identity_bound=True, secret=[REDACTED])"
        )
