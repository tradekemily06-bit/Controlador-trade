"""PostgreSQL-backed DB-API compatibility boundary for the timeframe monitor.

The monitor's existing SQL contract is retained; SQLite-only syntax is translated
at this boundary. PostgreSQL transactions provide cross-process leases and
idempotent result/outbox writes.
"""
from __future__ import annotations
import re
import math
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.postgres_tenant_context import postgres_tenant_assertion_scope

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

class _BooleanCursor:
    def __init__(self, value):
        self.rowcount = 1 if value else 0
        self._value = bool(value)
    def fetchone(self):
        return (self._value,) if self._value else None
    def fetchall(self):
        return [(self._value,)] if self._value else []
    def close(self):
        return None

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
        lowered=sql.lower()
        lease_table = None
        if "tenant_connection_timeframe_processing_lease" in lowered:
            lease_table = "controlador_tenant_connection_timeframe_processing_lease"
        elif "market_timeframe_processing_lease" in lowered:
            lease_table = "controlador_market_timeframe_processing_lease"
        if lease_table is not None:
            if lowered.startswith("insert"):
                key, token, expires_at, now = params
                ttl = max(1, min(3600, int(math.ceil(float(expires_at) - float(now)))))
                row = self._connection.execute("SELECT security.acquire_tenant_lease(%s,%s,%s,%s)", (lease_table, key, token, ttl)).fetchone()
                return _BooleanCursor(bool(row and row[0]))
            if lowered.startswith("update"):
                expires_at, key, token, now = params
                ttl = max(1, min(3600, int(math.ceil(float(expires_at) - float(now)))))
                row = self._connection.execute("SELECT security.renew_tenant_lease(%s,%s,%s,%s)", (lease_table, key, token, ttl)).fetchone()
                return _BooleanCursor(bool(row and row[0]))
            if lowered.startswith("delete"):
                key, token = params
                row = self._connection.execute("SELECT security.release_tenant_lease(%s,%s,%s)", (lease_table, key, token)).fetchone()
                return _BooleanCursor(bool(row and row[0]))
            if lowered.startswith("select"):
                key, token, now = params
                row = self._connection.execute("SELECT security.owns_tenant_lease(%s,%s,%s)", (lease_table, key, token)).fetchone()
                return _BooleanCursor(bool(row and row[0]))
            raise RuntimeError("unsupported direct PostgreSQL lease operation")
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
    """Tenant-scoped PostgreSQL adapter with a narrow background worker boundary."""
    def __init__(
        self, connection_factory: Callable[[], Any], *,
        schema_connection_factory: Callable[[], Any] | None = None,
        worker_connection_factory: Callable[[], Any] | None = None,
        tenant_assertion_signer: Any | None = None,
    ):
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        if worker_connection_factory is not None and not callable(worker_connection_factory):
            raise ValueError("worker_connection_factory must be callable")
        self._factory = connection_factory
        self._schema_factory = schema_connection_factory or connection_factory
        self._worker_factory = worker_connection_factory
        self._assertion_signer = tenant_assertion_signer
        self.shared_database = True
        self.production_durable = getattr(connection_factory, "production_durable", False) is True
        self._ready = False

    @property
    def ready_for_production(self) -> bool:
        return self._ready and self.production_durable

    def initialize_schema(self):
        PostgresTenantStorage(self._factory, schema_connection_factory=self._schema_factory).initialize_schema()
        self._ready = True

    def connect(self):
        if not self._ready:
            raise RuntimeError("PostgreSQL timeframe monitor schema has not been initialized")
        return _Connection(self._factory())

    @contextmanager
    def task_scope(self, context: TenantContext) -> Iterator[None]:
        if not isinstance(context, TenantContext):
            raise TypeError("verified TenantContext is required for worker task scope")
        if self._assertion_signer is None:
            raise RuntimeError("PostgreSQL worker assertion signer is not configured")
        assertion = self._assertion_signer.issue(tenant_id=context.tenant_id, subject_id=context.subject_id)
        with postgres_tenant_assertion_scope(assertion):
            yield

    def ensure_fiscal_owner_binding(self, context: TenantContext) -> str:
        if not isinstance(context, TenantContext):
            raise TypeError("verified TenantContext is required for fiscal owner binding")
        if self._assertion_signer is None:
            raise RuntimeError("fiscal owner binding requires a configured assertion signer")
        with self.task_scope(context):
            connection = self._factory()
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute("SELECT security.ensure_fiscal_owner_binding()")
                row = cursor.fetchone()
                if row is None or not isinstance(row[0], str) or not row[0]:
                    raise PermissionError("fiscal owner binding is unavailable or conflicts with legacy data")
                return row[0]
            finally:
                if cursor is not None:
                    cursor.close()
                connection.close()

    def list_active_watches(self, kind: str) -> list[dict[str, Any]]:
        if not self._ready:
            raise RuntimeError("PostgreSQL timeframe monitor schema has not been initialized")
        if kind not in {"account", "market"}:
            raise ValueError("unsupported timeframe watch kind")
        if self._worker_factory is None:
            raise RuntimeError("restricted PostgreSQL worker connection is not configured")
        connection = self._worker_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT tenant_id, subject_id, connection_id, symbol, timeframe, last_processed_candle, last_signal FROM security.list_active_timeframe_watches(%s)", (kind,))
            names = [getattr(column, "name", column[0]) for column in (cursor.description or ())]
            return [dict(zip(names, row)) for row in cursor.fetchall()]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
