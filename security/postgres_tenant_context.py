from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator


_current_assertion: ContextVar[str | None] = ContextVar(
    "controlador_postgres_tenant_assertion", default=None
)
_current_assertion_provider: ContextVar[Any | None] = ContextVar(
    "controlador_postgres_tenant_assertion_provider", default=None
)

_PROTECTED_TENANT_TABLES = (
    "controlador_tenant_state",
    "controlador_tenant_notification_outbox",
    "controlador_tenant_oauth_states",
    "controlador_tenant_oauth_tokens",
    "controlador_tenant_mt5_relay_tokens",
    "controlador_tenant_tradingview_webhook_secrets",
    "controlador_tenant_tradingview_alert_events",
    "controlador_tenant_signal_evidence",
    "controlador_tenant_signal_outcomes",
    "controlador_tenant_connection_timeframe_watch",
    "controlador_tenant_connection_timeframe_results",
    "controlador_tenant_connection_timeframe_processing_lease",
    "controlador_tenant_connection_notification_outbox",
    "controlador_market_timeframe_watch_v2",
    "controlador_market_timeframe_results_v2",
    "controlador_market_timeframe_processing_lease",
    "controlador_tenant_news_evidence",
    "controlador_tenant_market_snapshots",
    "controlador_tenant_strategy_experiment_locks",
    "controlador_tenant_strategy_trials",
    "controlador_tenant_strategy_robustness_assessments",
    "controlador_tenant_operation_learning_locks",
    "controlador_tenant_operation_learning",
    "controlador_assistant_conversations",
    "controlador_assistant_messages",
    "controlador_fiscal_reserve_settings",
    "controlador_fiscal_reserve_entries",
    "controlador_fiscal_reserve_pending_foreign",
    "controlador_fiscal_pending_reviews",
    "controlador_fiscal_reserve_pending_domestic",
    "controlador_fiscal_domestic_pending_reviews",
    "controlador_tenant_directory",
    "controlador_tenant_memberships",
    "controlador_tenant_membership_audit",
    "controlador_economic_calendar_observations",
)

_ROLE_VALIDATION_SQL = """
SELECT
    (r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication),
    (NOT r.rolcanlogin OR NOT r.rolinherit),
    pg_has_role(current_user, %s, 'MEMBER'),
    (
        (pg_has_role(current_user, 'controlador_app', 'MEMBER') AND %s <> 'controlador_app')
        OR (pg_has_role(current_user, 'controlador_worker', 'MEMBER') AND %s <> 'controlador_worker')
        OR pg_has_role(current_user, 'controlador_identity_reader', 'MEMBER')
        OR pg_has_role(current_user, 'controlador_tenant_admin', 'MEMBER')
        OR pg_has_role(current_user, 'controlador_audit_reader', 'MEMBER')
        OR pg_has_role(current_user, 'controlador_calendar_ingester', 'MEMBER')
        OR pg_has_role(current_user, 'controlador_rls_verifier', 'MEMBER')
        OR pg_has_role(current_user, 'pg_read_all_data', 'MEMBER')
        OR pg_has_role(current_user, 'pg_write_all_data', 'MEMBER')
        OR pg_has_role(current_user, 'pg_read_server_files', 'MEMBER')
        OR pg_has_role(current_user, 'pg_write_server_files', 'MEMBER')
        OR pg_has_role(current_user, 'pg_execute_server_program', 'MEMBER')
        OR pg_has_role(current_user, 'pg_create_subscription', 'MEMBER')
        OR pg_has_role(current_user, 'pg_signal_backend', 'MEMBER')
        OR pg_has_role(current_user, 'pg_database_owner', 'MEMBER')
    ),
    (
        has_schema_privilege(current_user, current_schema(), 'CREATE')
        OR has_schema_privilege(current_user, 'security', 'CREATE')
        OR EXISTS (
            SELECT 1 FROM pg_namespace n
            WHERE n.nspname IN (current_schema(), 'security')
              AND n.nspowner::regrole::text = r.rolname
        )
    ),
    EXISTS (
        SELECT 1
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relowner::regrole::text = r.rolname
          AND (
              (n.nspname = current_schema() AND c.relname = ANY(%s))
              OR (n.nspname = 'security' AND c.relname = 'rls_signing_keys')
          )
    )
FROM pg_roles r
WHERE r.rolname = current_user
"""


def current_postgres_tenant_assertion() -> str | None:
    """Return a current assertion for this request/task, never a global value."""
    provider = _current_assertion_provider.get()
    if callable(provider):
        return provider()
    return _current_assertion.get()


@contextmanager
def postgres_tenant_assertion_scope(assertion: str) -> Iterator[None]:
    if not isinstance(assertion, str) or not assertion or len(assertion) > 8192:
        raise ValueError("a valid signed PostgreSQL tenant assertion is required")
    if assertion.count(".") != 1:
        raise ValueError("malformed signed PostgreSQL tenant assertion")
    token = _current_assertion.set(assertion)
    provider_token = _current_assertion_provider.set(None)
    try:
        yield
    finally:
        _current_assertion_provider.reset(provider_token)
        _current_assertion.reset(token)


@contextmanager
def postgres_tenant_task_scope(assertion_signer: Any, tenant_context: Any) -> Iterator[str]:
    """Bind a signed tenant+subject assertion for one already-authorized worker task.

    The context must come from a trusted, leased task record whose tenant and
    subject ownership was verified before this function is called. Never build
    it from a user-supplied job payload or an unscoped queue scan.
    """
    from security.tenant_context import TenantContext

    if not callable(getattr(assertion_signer, "issue", None)):
        raise TypeError("a trusted PostgreSQL assertion signer is required")
    if not isinstance(tenant_context, TenantContext):
        raise TypeError("a verified TenantContext is required for worker tasks")
    def issue_for_this_statement() -> str:
        return assertion_signer.issue(
            tenant_id=tenant_context.tenant_id,
            subject_id=tenant_context.subject_id,
        )

    assertion = issue_for_this_statement()
    token = _current_assertion.set(assertion)
    provider_token = _current_assertion_provider.set(issue_for_this_statement)
    try:
        yield assertion
    finally:
        _current_assertion_provider.reset(provider_token)
        _current_assertion.reset(token)


class _ScopedCursor:
    def __init__(self, connection: "_ScopedConnection", cursor: Any) -> None:
        self._connection = connection
        self._cursor = cursor

    def execute(self, query: str, params: Any = None) -> Any:
        assertion = self._connection._assertion_provider()
        if not isinstance(assertion, str) or not assertion:
            raise RuntimeError("tenant assertion context is no longer active")
        self._cursor.execute(
            "SELECT set_config('app.tenant_assertion', %s, true)",
            (assertion,),
        )
        if params is None:
            return self._cursor.execute(query)
        return self._cursor.execute(query, params)

    def executemany(self, query: str, params_seq: Any) -> Any:
        assertion = self._connection._assertion_provider()
        if not isinstance(assertion, str) or not assertion:
            raise RuntimeError("tenant assertion context is no longer active")
        self._cursor.execute(
            "SELECT set_config('app.tenant_assertion', %s, true)",
            (assertion,),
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
    def __init__(self, connection: Any, assertion_provider: Any) -> None:
        self._connection = connection
        self._assertion_provider = assertion_provider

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

    def __init__(
        self,
        connection_factory: Any,
        *,
        required_group: str = "controlador_app",
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        if required_group not in {"controlador_app", "controlador_worker"}:
            raise ValueError("required_group must be controlador_app or controlador_worker")
        self._connection_factory = connection_factory
        self.required_group = required_group
        self.shared_database = getattr(connection_factory, "shared_database", False)
        self.production_durable = getattr(connection_factory, "production_durable", False)

    def _validate_database_role(self, connection: Any) -> None:
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                _ROLE_VALIDATION_SQL,
                (
                    self.required_group,
                    self.required_group,
                    self.required_group,
                    list(_PROTECTED_TENANT_TABLES),
                ),
            )
            row = cursor.fetchone()
            if (
                row is None
                or len(row) != 6
                or row[0] is not False
                or row[1] is not False
                or row[2] is not True
                or row[3] is not False
                or row[4] is not False
                or row[5] is not False
            ):
                raise RuntimeError(
                    "PostgreSQL login is not a restricted member of the required role; "
                    "superuser, BYPASSRLS, elevated memberships, schema CREATE and table ownership are forbidden"
                )
        finally:
            if cursor is not None:
                cursor.close()

    def __call__(self) -> _ScopedConnection:
        # Check that an authenticated scope exists without consuming a fresh
        # worker assertion; the scoped cursor obtains a new assertion per SQL.
        assertion = _current_assertion.get()
        if assertion is None:
            raise RuntimeError(
                "tenant-scoped PostgreSQL connection requested outside an authenticated tenant request"
            )
        connection = self._connection_factory()
        try:
            if getattr(connection, "autocommit", False) is True:
                raise RuntimeError(
                    "tenant-scoped PostgreSQL connections must use explicit transactions (autocommit=False)"
                )
            self._validate_database_role(connection)
            return _ScopedConnection(connection, current_postgres_tenant_assertion)
        except Exception:
            connection.close()
            raise

    def __repr__(self) -> str:
        return (
            "PostgresTenantAssertionConnectionFactory("
            f"shared_database={self.shared_database!r}, "
            f"required_group={self.required_group!r}, request_scoped=True)"
        )
