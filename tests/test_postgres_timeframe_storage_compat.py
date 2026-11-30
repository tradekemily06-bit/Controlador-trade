from __future__ import annotations

from integration.postgres_tenant_connection_timeframe_storage import _Connection


class _Description:
    def __init__(self, name):
        self.name = name

    def __getitem__(self, index):
        return self.name if index == 0 else None


class _Cursor:
    def __init__(self, rows=(), description=None, rowcount=1):
        self.rows = list(rows)
        self.description = description
        self.rowcount = rowcount
        self.statement = None
        self.params = None

    def execute(self, statement, params):
        self.statement = statement
        self.params = params

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def close(self):
        pass


class _RawConnection:
    def __init__(self, cursor):
        self.current = cursor
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return self.current

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def test_sqlite_placeholders_and_insert_or_ignore_are_translated_for_postgres():
    cursor = _Cursor()
    raw = _RawConnection(cursor)
    connection = _Connection(raw)

    result = connection.execute(
        "INSERT OR IGNORE INTO tenant_connection_timeframe_results (tenant_id, candle_at) VALUES (?, ?)",
        ("tenant-a", "2026-11-30T10:00:00+00:00"),
    )

    assert cursor.statement == (
        "INSERT INTO controlador_tenant_connection_timeframe_results (tenant_id, candle_at) "
        "VALUES (%s, %s) ON CONFLICT DO NOTHING"
    )
    assert cursor.params == ("tenant-a", "2026-11-30T10:00:00+00:00")
    assert "controlador_tenant_connection_timeframe_results" in cursor.statement
    assert result.rowcount == 1


def test_begin_immediate_is_deferred_to_postgresql_first_statement():
    cursor = _Cursor()
    raw = _RawConnection(cursor)
    connection = _Connection(raw)

    result = connection.execute("BEGIN IMMEDIATE")

    assert result.rowcount == 0
    assert cursor.statement is None


def test_postgres_rows_support_named_and_positional_access_and_dict_conversion():
    cursor = _Cursor(
        rows=[("tenant-a", "EURUSD")],
        description=[_Description("tenant_id"), _Description("symbol")],
    )
    raw = _RawConnection(cursor)
    result = _Connection(raw).execute("SELECT tenant_id, symbol FROM watches").fetchone()

    assert result[0] == "tenant-a"
    assert result["symbol"] == "EURUSD"
    assert dict(result) == {"tenant_id": "tenant-a", "symbol": "EURUSD"}
