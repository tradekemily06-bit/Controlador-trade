"""Shared PostgreSQL DB-API adapter for the generic market timeframe monitor."""
from __future__ import annotations

import re
from typing import Any, Callable

from security.postgres_tenant_storage import PostgresTenantStorage


class _Row(dict):
    def __init__(self, names, values):
        super().__init__(zip(names, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class _Cursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rowcount = cursor.rowcount
        self._names = [
            getattr(column, "name", column[0])
            for column in (cursor.description or ())
        ]

    def _row(self, row):
        return None if row is None else _Row(self._names, row)

    def fetchone(self):
        return self._row(self._cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self._cursor.fetchall()]

    def close(self):
        self._cursor.close()


class _Connection:
    def __init__(self, connection):
        self._connection = connection

    @property
    def row_factory(self):
        return None

    @row_factory.setter
    def row_factory(self, value):
        # The adapter returns mapping rows independent of driver row factories.
        return None

    def execute(self, statement, params=()):
        sql = statement.strip()
        if re.match(r"^INSERT\s+OR\s+IGNORE\s+INTO\b", sql, re.IGNORECASE):
            sql = re.sub(
                r"^INSERT\s+OR\s+IGNORE\s+INTO\b",
                "INSERT INTO", sql, count=1, flags=re.IGNORECASE,
            )
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        for table_name in (
            "market_timeframe_watch_v2",
            "market_timeframe_results_v2",
        ):
            sql = re.sub(
                r"\b" + table_name + r"\b",
                "controlador_" + table_name,
                sql,
            )
        sql = sql.replace("?", "%s")
        cursor = self._connection.cursor()
        cursor.execute(sql, params)
        return _Cursor(cursor)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


class PostgresMarketTimeframeStorage:
    """Shared PostgreSQL storage for generic tenant/subject timeframe watches."""

    def __init__(self, connection_factory: Callable[[], Any]):
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self._factory = connection_factory
        self._tenant_storage = PostgresTenantStorage(connection_factory)
        self._ready = False

    def initialize_schema(self):
        if self._ready:
            return
        self._tenant_storage.initialize_schema()
        self._ready = True


    # The same database provider also exposes the atomic tenant-state contract
    # used by the append-only timeframe-cycle ledger.
    def get(self, context, key):
        self.initialize_schema()
        return self._tenant_storage.get(context, key)

    def put(self, context, key, value):
        self.initialize_schema()
        return self._tenant_storage.put(context, key, value)

    def delete(self, context, key):
        self.initialize_schema()
        return self._tenant_storage.delete(context, key)

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        self.initialize_schema()
        return self._tenant_storage.append_unique_list_item(
            context, key, item, unique_field=unique_field, limit=limit
        )

    def put_if_absent_with_index(
        self, context, record_key, record_value, index_key, index_item,
        *, unique_field, limit,
    ):
        self.initialize_schema()
        return self._tenant_storage.put_if_absent_with_index(
            context, record_key, record_value, index_key, index_item,
            unique_field=unique_field, limit=limit,
        )

    def upsert_unique_list_item(self, context, key, item, *, unique_fields, limit):
        self.initialize_schema()
        return self._tenant_storage.upsert_unique_list_item(
            context, key, item, unique_fields=unique_fields, limit=limit
        )

    def update_list_item(self, context, key, *, match_field, match_value, updates):
        self.initialize_schema()
        return self._tenant_storage.update_list_item(
            context, key, match_field=match_field, match_value=match_value,
            updates=updates,
        )

    def update_list_item_unique(
        self, context, key, *, match_field, match_value, updates, unique_fields,
    ):
        self.initialize_schema()
        return self._tenant_storage.update_list_item_unique(
            context, key, match_field=match_field, match_value=match_value,
            updates=updates, unique_fields=unique_fields,
        )

    def connect(self):
        if not self._ready:
            raise RuntimeError("PostgreSQL generic timeframe schema has not been initialized")
        return _Connection(self._factory())
