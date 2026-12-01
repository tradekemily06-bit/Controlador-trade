from __future__ import annotations

from typing import Any

from security.postgres_tenant_context import current_postgres_tenant_assertion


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
    """Inject a request/task assertion before every statement on a tenant connection.

    Keep raw factories separate for migrations and identity lookup. This wrapper
    must be used only with a restricted, non-owner, non-BYPASSRLS data role.
    """

    def __init__(self, connection_factory: Any) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        self._connection_factory = connection_factory
        self.request_scoped = True
        self.shared_database = getattr(connection_factory, "shared_database", False)
        self.production_durable = getattr(connection_factory, "production_durable", False)

    def __call__(self) -> _ScopedConnection:
        assertion = current_postgres_tenant_assertion()
        if assertion is None:
            raise RuntimeError(
                "tenant-scoped PostgreSQL connection requested outside an authenticated request/task"
            )
        connection = self._connection_factory()
        if getattr(connection, "autocommit", False) is True:
            try:
                connection.close()
            finally:
                raise RuntimeError(
                    "tenant-scoped PostgreSQL connections require autocommit=False"
                )
        return _ScopedConnection(connection, assertion)

    def __repr__(self) -> str:
        return (
            "PostgresTenantAssertionConnectionFactory("
            f"shared_database={self.shared_database!r}, request_scoped=True)"
        )
