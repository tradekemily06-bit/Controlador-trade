"""PostgreSQL-backed DB-API compatibility boundary for the timeframe monitor.

The monitor's existing SQL contract is retained; SQLite-only syntax is translated
at this boundary. PostgreSQL transactions provide cross-process leases and
idempotent result/outbox writes.
"""
from __future__ import annotations
import re
from typing import Any, Callable
from security.postgres_tenant_storage import PostgresTenantStorage
from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    current_postgres_worker_data_scope,
)

class _Row(dict):
    def __init__(self, names, values):
        super().__init__(zip(names, values))
        self._values=tuple(values)
    def __getitem__(self,key):
        if isinstance(key,int): return self._values[key]
        return super().__getitem__(key)

class _Cursor:
    def __init__(self,cursor):
        self._cursor=cursor
        self.rowcount=cursor.rowcount
        self._names=[getattr(col,"name",col[0]) for col in (cursor.description or ())]
    def _row(self,row):
        return None if row is None else _Row(self._names,row)
    def fetchone(self): return self._row(self._cursor.fetchone())
    def fetchall(self): return [self._row(row) for row in self._cursor.fetchall()]
    def close(self): self._cursor.close()

class _EmptyCursor:
    rowcount=0
    def fetchone(self): return None
    def fetchall(self): return []
    def close(self): return None

class _Connection:
    def __init__(self,connection): self._connection=connection
    @property
    def row_factory(self): return None
    @row_factory.setter
    def row_factory(self,value): pass
    def execute(self,statement,params=()):
        sql=statement.strip()
        if sql.upper()=="BEGIN IMMEDIATE":
            # SQLite explicitly begins a write transaction. Preserve that boundary
            # for autocommit PostgreSQL connections, but avoid nested BEGIN calls.
            info=getattr(self._connection,"info",None)
            status=getattr(info,"transaction_status",None)
            if status is not None and int(status)==0:
                cursor=self._connection.cursor()
                cursor.execute("BEGIN")
                return _Cursor(cursor)
            return _EmptyCursor()
        if re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b",sql,re.IGNORECASE):
            sql=re.sub(r"^INSERT\s+OR\s+IGNORE\s+INTO\b","INSERT INTO",sql,count=1,flags=re.IGNORECASE)
            sql=sql.rstrip().rstrip(";")+" ON CONFLICT DO NOTHING"
        table_names = (
            "tenant_connection_timeframe_watch",
            "tenant_connection_timeframe_results",
            "tenant_connection_timeframe_processing_lease",
            "tenant_connection_notification_outbox",
            "market_timeframe_watch_v2",
            "market_timeframe_results_v2",
            "market_timeframe_processing_lease",
            "tenant_market_snapshots",
            "tenant_strategy_trials",
            "tenant_strategy_robustness_assessments",
            "tenant_strategy_experiment_locks",
            "tenant_operation_learning",
            "tenant_operation_learning_locks",
            "economic_calendar_observations",
            "fiscal_reserve_settings",
            "fiscal_reserve_entries",
            "fiscal_reserve_pending_foreign",
            "fiscal_pending_reviews",
            "fiscal_reserve_pending_domestic",
            "fiscal_domestic_pending_reviews",
        )
        for table_name in table_names:
            sql=re.sub(r"\b"+table_name+r"\b","controlador_"+table_name,sql)
        sql=sql.replace("?","%s")
        sql=re.sub(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)", r"%(\1)s", sql)
        cursor=self._connection.cursor()
        cursor.execute(sql,params)
        return _Cursor(cursor)
    def executemany(self,statement,seq_of_params):
        sql=statement.strip()
        if re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b",sql,re.IGNORECASE):
            sql=re.sub(r"^INSERT\s+OR\s+IGNORE\s+INTO\b","INSERT INTO",sql,count=1,flags=re.IGNORECASE)
            sql=sql.rstrip().rstrip(";")+" ON CONFLICT DO NOTHING"
        table_names = (
            "tenant_connection_timeframe_watch",
            "tenant_connection_timeframe_results",
            "tenant_connection_timeframe_processing_lease",
            "tenant_connection_notification_outbox",
            "market_timeframe_watch_v2",
            "market_timeframe_results_v2",
            "market_timeframe_processing_lease",
            "tenant_market_snapshots",
            "tenant_strategy_trials",
            "tenant_strategy_robustness_assessments",
            "tenant_strategy_experiment_locks",
            "tenant_operation_learning",
            "tenant_operation_learning_locks",
            "economic_calendar_observations",
            "fiscal_reserve_settings",
            "fiscal_reserve_entries",
            "fiscal_reserve_pending_foreign",
            "fiscal_pending_reviews",
            "fiscal_reserve_pending_domestic",
            "fiscal_domestic_pending_reviews",
        )
        for table_name in table_names:
            sql=re.sub(r"\b"+table_name+r"\b","controlador_"+table_name,sql)
        sql=sql.replace("?","%s")
        sql=re.sub(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)", r"%(\1)s", sql)
        cursor=self._connection.cursor()
        cursor.executemany(sql,seq_of_params)
        return _Cursor(cursor)
    def commit(self): self._connection.commit()
    def rollback(self): self._connection.rollback()
    def close(self): self._connection.close()
    def __enter__(self): return self
    def __exit__(self,exc_type,exc,tb):
        try:
            if exc_type is None: self.commit()
            else: self.rollback()
        finally: self.close()
        return False

class PostgresTenantConnectionTimeframeStorage:
    """Shared PostgreSQL adapter for the existing tenant timeframe monitor."""
    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
        worker_connection_factory: Callable[[], Any] | None = None,
        worker_data_connection_factory: Callable[[], Any] | None = None,
    ):
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        if worker_connection_factory is not None:
            if not callable(worker_connection_factory):
                raise ValueError("worker_connection_factory must be callable")
            if getattr(worker_connection_factory, "shared_database", False) is not True:
                raise RuntimeError("shared PostgreSQL worker provider attestation is required")
        self._factory = connection_factory
        self._schema_factory = schema_connection_factory or connection_factory
        if worker_data_connection_factory is not None:
            if not callable(worker_data_connection_factory):
                raise ValueError("worker_data_connection_factory must be callable")
            if getattr(worker_data_connection_factory, "shared_database", False) is not True:
                raise RuntimeError("shared PostgreSQL worker-data provider attestation is required")
        self._worker_factory = worker_connection_factory
        self._worker_data_raw_factory = worker_data_connection_factory
        self._worker_data_factory = (
            PostgresTenantAssertionConnectionFactory(worker_data_connection_factory)
            if worker_data_connection_factory is not None else None
        )
        self.shared_database = True
        self._ready = False
        # Worker readiness is granted only after the separate worker login
        # successfully executes every bounded claim function with its DB-held key.
        self.worker_lease_isolation_verified = False
        self.worker_readiness_error: str | None = None

    @property
    def production_durable(self) -> bool:
        # Re-evaluate the signed durability attestation; never cache expiry.
        return getattr(self._factory, "production_durable", False) is True

    @property
    def fiscal_ready_for_production(self) -> bool:
        # Fiscal requests do not depend on the unrelated timeframe worker lease.
        return self._ready and self.production_durable

    @property
    def backup_restore_verified(self) -> bool:
        # A durability manifest alone is not proof of a successful restore drill.
        return getattr(self._factory, "backup_restore_verified", False) is True

    @property
    def ready_for_production(self) -> bool:
        return (
            self._ready
            and self.production_durable
            and self.worker_lease_isolation_verified
        )

    def is_fiscal_owner_current(self, owner_id: str) -> bool:
        if not isinstance(owner_id, str) or not owner_id.strip() or len(owner_id) > 512:
            raise ValueError("fiscal owner key is invalid")
        if not self._ready:
            raise RuntimeError("PostgreSQL fiscal schema has not been verified")
        # This narrow SECURITY DEFINER function checks the signed tenant assertion
        # and exact issuer/tenant/subject binding without exposing the binding table.
        with self.connect() as connection:
            row = connection.execute(
                "SELECT security.fiscal_owner_is_current(?) AS is_current",
                (owner_id,),
            ).fetchone()
        return bool(row["is_current"]) if row is not None else False

    def initialize_schema(self):
        storage = PostgresTenantStorage(
            self._factory,
            schema_connection_factory=self._schema_factory,
        )
        if getattr(self._schema_factory, "schema_migrations_allowed", False) is True:
            # Only a separately configured schema-owner identity may apply DDL.
            # A backup/restore durability attestation is not a migration grant.
            storage.initialize_schema()
        else:
            # Runtime logins verify schema state; they never execute DDL.
            storage.verify_schema(connection_factory=self._schema_factory)
        self._ready = True
        self.worker_lease_isolation_verified = False
        self.worker_readiness_error = None
        if self._worker_factory is not None and self._worker_data_raw_factory is not None:
            readiness_stage = "worker_provider_attestation"
            try:
                base_provider = getattr(self._factory, "_connection_factory", self._factory)
                base_host = getattr(base_provider, "database_host", None)
                base_database = getattr(base_provider, "database_name", None)
                for label, provider in (
                    ("claim worker", self._worker_factory),
                    ("worker data", self._worker_data_raw_factory),
                ):
                    if getattr(provider, "shared_database", False) is not True:
                        raise RuntimeError(f"{label} must use the attested shared database")
                    worker_host = getattr(provider, "database_host", None)
                    worker_database = getattr(provider, "database_name", None)
                    if (
                        base_host is not None and worker_host != base_host
                    ) or (
                        base_database is not None and worker_database != base_database
                    ):
                        raise RuntimeError(
                            f"{label} must connect to the same attested PostgreSQL host and database"
                        )
                readiness_stage = "claim_login"
                # Readiness must be side-effect free: calling a claim function
                # here would reserve a real task and discard its lease/assertion.
                # Verify catalog visibility, EXECUTE grants and role isolation only.
                worker_connection = self._worker_factory()
                worker_cursor = None
                try:
                    worker_cursor = worker_connection.cursor()
                    worker_cursor.execute(
                        """
                        SELECT
                            (SELECT rolsuper FROM pg_roles WHERE rolname=current_user),
                            (SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user),
                            pg_has_role(current_user, 'controlador_background_worker', 'USAGE'),
                            pg_has_role(current_user, 'controlador_app', 'USAGE'),
                            pg_has_role(current_user, 'controlador_timeframe_worker_data', 'USAGE'),
                            pg_has_role(current_user, 'controlador_identity_reader', 'USAGE'),
                            pg_has_role(current_user, 'controlador_membership_admin', 'USAGE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_watch'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_market_timeframe_watch_v2'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_notification_outbox'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_processing_lease'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_market_timeframe_processing_lease'), 'SELECT'),
                            COALESCE((
                                SELECT has_table_privilege(current_user, c.oid, 'SELECT')
                                FROM pg_class AS c
                                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                                WHERE n.nspname = 'security' AND c.relname = 'rls_signing_keys'
                            ), FALSE)
                        """
                    )
                    worker_flags = worker_cursor.fetchone()
                    if worker_flags != (
                        False, False, True, False, False, False, False,
                        False, False, False, False, False, False
                    ):
                        raise RuntimeError("timeframe claim-worker login has unexpected privileges")
                    for function_name in (
                        "controlador_claim_tenant_connection_timeframe_work",
                        "controlador_claim_market_timeframe_work",
                        "controlador_claim_tenant_notification_owners",
                    ):
                        worker_cursor.execute(
                            """
                            SELECT
                                to_regprocedure(format('%%I.%%I(integer)', current_schema(), %s::text)) IS NOT NULL,
                                has_function_privilege(
                                    current_user,
                                    format('%%I.%%I(integer)', current_schema(), %s::text),
                                    'EXECUTE'
                                )
                            """,
                            (function_name, function_name),
                        )
                        if worker_cursor.fetchone() != (True, True):
                            raise RuntimeError("timeframe claim function is unavailable or not executable")
                    worker_connection.commit()
                finally:
                    if worker_cursor is not None:
                        worker_cursor.close()
                    worker_connection.close()
                readiness_stage = "worker_data_login"
                worker_data_connection = self._worker_data_raw_factory()
                worker_data_cursor = None
                try:
                    worker_data_cursor = worker_data_connection.cursor()
                    worker_data_cursor.execute(
                        """
                        SELECT
                            (SELECT rolsuper FROM pg_roles WHERE rolname=current_user),
                            (SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user),
                            pg_has_role(current_user, 'controlador_timeframe_worker_data', 'USAGE'),
                            pg_has_role(current_user, 'controlador_app', 'USAGE'),
                            pg_has_role(current_user, 'controlador_background_worker', 'USAGE'),
                            pg_has_role(current_user, 'controlador_identity_reader', 'USAGE'),
                            pg_has_role(current_user, 'controlador_membership_admin', 'USAGE'),
                            pg_has_role(current_user, 'controlador_tenant_provisioner', 'USAGE'),
                            pg_has_role(current_user, 'controlador_audit_reader', 'USAGE'),
                            pg_has_role(current_user, 'controlador_calendar_ingester', 'USAGE'),
                            pg_has_role(current_user, 'controlador_rls_verifier', 'USAGE'),
                            has_schema_privilege(current_user, 'security', 'USAGE'),
                            has_function_privilege(current_user, 'security.current_tenant_id()', 'EXECUTE'),
                            has_function_privilege(current_user, 'security.current_subject_id()', 'EXECUTE'),
                            has_function_privilege(current_user, 'security.current_issuer()', 'EXECUTE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_state'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_watch'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_results'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_processing_lease'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_market_timeframe_watch_v2'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_market_timeframe_results_v2'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_connection_notification_outbox'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_oauth_tokens'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_mt5_relay_tokens'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_signal_evidence'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_signal_outcomes'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_market_snapshots'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_assistant_conversations'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_assistant_messages'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_fiscal_reserve_entries'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_memberships'), 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_tradingview_webhook_secrets'), 'SELECT'),
                            has_table_privilege(current_user, 'security.rls_signing_keys', 'SELECT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_assistant_conversations'), 'INSERT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_assistant_conversations'), 'UPDATE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_assistant_conversations'), 'DELETE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_fiscal_reserve_entries'), 'INSERT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_fiscal_reserve_entries'), 'UPDATE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_fiscal_reserve_entries'), 'DELETE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_memberships'), 'INSERT'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_memberships'), 'UPDATE'),
                            has_table_privilege(current_user, format('%I.%I', current_schema(), 'controlador_tenant_memberships'), 'DELETE'),
                            has_table_privilege(current_user, 'security.rls_signing_keys', 'INSERT'),
                            has_table_privilege(current_user, 'security.rls_signing_keys', 'UPDATE'),
                            has_table_privilege(current_user, 'security.rls_signing_keys', 'DELETE')
                        """
                    )
                    worker_data_flags = worker_data_cursor.fetchone()
                    if worker_data_flags != (
                        False, False, True, False, False, False, False, False, False, False, False,
                        True, True, True, True,
                        True, True, True, True, True, True, True, True, True, True, True, True,
                        False, False, False, False, False, False,
                        False, False, False, False, False, False,
                        False, False, False, False, False, False
                    ):
                        raise RuntimeError("timeframe worker-data login has unexpected privileges")
                    worker_data_cursor.execute(
                        """
                        SELECT count(*)
                        FROM pg_class AS c
                        JOIN pg_namespace AS n ON n.oid=c.relnamespace
                        WHERE n.nspname=current_schema()
                          AND c.relowner=(SELECT oid FROM pg_roles WHERE rolname=current_user)
                        """
                    )
                    if int(worker_data_cursor.fetchone()[0]) != 0:
                        raise RuntimeError("timeframe worker-data login must not own protected tables")
                    worker_data_connection.commit()
                finally:
                    if worker_data_cursor is not None:
                        worker_data_cursor.close()
                    worker_data_connection.close()
                self.worker_lease_isolation_verified = True
            except Exception as exc:
                # Keep the worker path closed on every failure. Expose only the
                # exception class for diagnostics; never log credentials,
                # assertion contents, SQL parameters, or tenant data.
                self.worker_lease_isolation_verified = False
                diagnostic = getattr(getattr(exc, "diag", None), "message_primary", None)
                sqlstate = getattr(exc, "sqlstate", None)
                safe_message = re.sub(r"[\\r\\n]+", " ", str(diagnostic or ""))[:180]
                self.worker_readiness_error = (
                    f"{readiness_stage}:{type(exc).__name__}:"
                    f"{sqlstate or 'no-sqlstate'}:{safe_message}"
                )

    def _claim_worker_rows(self, function_name: str, limit: int) -> list[dict[str, Any]]:
        if not self._ready or not self.worker_lease_isolation_verified or self._worker_factory is None:
            raise RuntimeError("scoped PostgreSQL worker identity and lease API are not verified")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("worker claim limit must be between 1 and 500")
        connection = self._worker_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(f"SELECT * FROM {function_name}(%s)", (limit,))
            names = [getattr(column, "name", column[0]) for column in (cursor.description or ())]
            rows = [dict(zip(names, row)) for row in cursor.fetchall()]
            for row in rows:
                if (
                    not isinstance(row.get("tenant_id"), str) or not row["tenant_id"]
                    or not isinstance(row.get("subject_id"), str) or not row["subject_id"]
                    or not isinstance(row.get("tenant_assertion"), str)
                    or row["tenant_assertion"].count(".") != 1
                ):
                    raise RuntimeError("worker claim returned an invalid tenant assertion scope")
            connection.commit()
            return rows
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def claim_tenant_connection_timeframe_work(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._claim_worker_rows("controlador_claim_tenant_connection_timeframe_work", limit)

    def claim_market_timeframe_work(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._claim_worker_rows("controlador_claim_market_timeframe_work", limit)

    def claim_tenant_notification_owners(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._claim_worker_rows("controlador_claim_tenant_notification_owners", limit)

    def connect(self):
        if not self._ready: raise RuntimeError("PostgreSQL timeframe monitor schema has not been initialized")
        if current_postgres_worker_data_scope():
            if not self.worker_lease_isolation_verified or self._worker_data_factory is None:
                raise RuntimeError("restricted PostgreSQL timeframe worker-data role is not verified")
            return _Connection(self._worker_data_factory())
        return _Connection(self._factory())
