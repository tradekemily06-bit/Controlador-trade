from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Barrier

import pytest

from security.schema_migrations import (
    Migration,
    MigrationError,
    apply_migrations,
    current_schema_version,
)


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    return connection


def test_applies_ordered_migrations_and_records_checksums() -> None:
    connection = _connection()
    migrations = (
        Migration(1, "create records", "CREATE TABLE records (id INTEGER PRIMARY KEY);"),
        Migration(2, "add value", "ALTER TABLE records ADD COLUMN value TEXT;"),
    )

    assert current_schema_version(connection) == 0
    assert apply_migrations(connection, migrations) == 2
    assert current_schema_version(connection) == 2
    assert [row[0] for row in connection.execute("PRAGMA table_info(records)")] == [
        0, 1
    ]
    assert apply_migrations(connection, migrations) == 2
    assert connection.execute(
        "SELECT COUNT(*) FROM controlador_schema_migrations"
    ).fetchone()[0] == 2


def test_executes_multiple_same_line_statements_without_implicit_commit() -> None:
    connection = _connection()
    migrations = (
        Migration(
            1,
            "create related tables",
            "CREATE TABLE records (id INTEGER PRIMARY KEY); CREATE TABLE audit (id INTEGER PRIMARY KEY);",
        ),
    )

    assert apply_migrations(connection, migrations) == 1
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"records", "audit", "controlador_schema_migrations"} <= tables
    assert current_schema_version(connection) == 1


def test_keeps_trigger_body_semicolons_inside_one_statement() -> None:
    connection = _connection()
    migrations = (
        Migration(
            1,
            "create records and audit trigger",
            "CREATE TABLE records (id INTEGER PRIMARY KEY);"
            "CREATE TABLE audit (record_id INTEGER);"
            "CREATE TRIGGER records_audit AFTER INSERT ON records "
            "BEGIN INSERT INTO audit(record_id) VALUES (NEW.id); "
            "INSERT INTO audit(record_id) VALUES (NEW.id); END;",
        ),
    )

    apply_migrations(connection, migrations)
    connection.execute("INSERT INTO records(id) VALUES (7)")
    assert connection.execute(
        "SELECT COUNT(*) FROM audit WHERE record_id=7"
    ).fetchone()[0] == 2


def test_serializes_concurrent_migration_attempts_across_connections(tmp_path) -> None:
    database = tmp_path / "concurrent-migrations.sqlite3"
    barrier = Barrier(2)
    migrations = (
        Migration(1, "create records", "CREATE TABLE records (id INTEGER PRIMARY KEY);"),
    )

    def apply_from_independent_connection() -> int:
        connection = sqlite3.connect(database, timeout=10)
        try:
            barrier.wait(timeout=5)
            return apply_migrations(connection, migrations)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda _index: apply_from_independent_connection(), range(2)
        ))

    assert results == [1, 1]
    with sqlite3.connect(database) as connection:
        assert current_schema_version(connection) == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM controlador_schema_migrations"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='records'"
        ).fetchone()[0] == 1


def test_preserves_semicolons_inside_literals_and_comments() -> None:
    connection = _connection()
    migrations = (
        Migration(
            1,
            "create semicolon data",
            "CREATE TABLE records (value TEXT); "
            "INSERT INTO records(value) VALUES ('alpha;beta'); "
            "-- comment with ; must not split a statement\n"
            "CREATE TABLE audit (note TEXT);",
        ),
    )

    apply_migrations(connection, migrations)
    assert connection.execute(
        "SELECT value FROM records"
    ).fetchone()[0] == "alpha;beta"
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='audit'"
    ).fetchone()[0] == 1


def test_rejects_checksum_or_name_drift_without_changing_schema() -> None:
    connection = _connection()
    original = Migration(1, "create records", "CREATE TABLE records (id INTEGER PRIMARY KEY);")
    apply_migrations(connection, (original,))

    with pytest.raises(MigrationError, match="history mismatch"):
        apply_migrations(
            connection,
            (Migration(1, "create records", "CREATE TABLE records (id TEXT);"),),
        )
    with pytest.raises(MigrationError, match="history mismatch"):
        apply_migrations(
            connection,
            (Migration(1, "renamed migration", original.sql),),
        )
    assert current_schema_version(connection) == 1
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='records'"
    ).fetchone()[0] == 1


def test_rolls_back_schema_and_history_when_a_migration_fails() -> None:
    connection = _connection()
    migrations = (
        Migration(1, "create records", "CREATE TABLE records (id INTEGER PRIMARY KEY);"),
        Migration(2, "invalid statement", "THIS IS NOT SQL;"),
    )

    with pytest.raises(sqlite3.OperationalError):
        apply_migrations(connection, migrations)
    assert current_schema_version(connection) == 0
    assert connection.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='records'"
    ).fetchone()[0] == 0


def test_rejects_incomplete_or_out_of_order_migration_history() -> None:
    connection = _connection()
    with pytest.raises(MigrationError, match="complete from version 1"):
        apply_migrations(
            connection,
            (Migration(2, "skip version one", "CREATE TABLE records (id INTEGER);"),),
        )
    with pytest.raises(MigrationError, match="strictly increasing"):
        apply_migrations(
            connection,
            (
                Migration(2, "second", "CREATE TABLE records (id INTEGER);"),
                Migration(1, "first", "CREATE TABLE other (id INTEGER);"),
            ),
        )
    assert current_schema_version(connection) == 0


def test_rejects_database_ahead_of_available_migration_history() -> None:
    connection = _connection()
    apply_migrations(
        connection,
        (
            Migration(1, "first", "CREATE TABLE records (id INTEGER);"),
            Migration(2, "second", "ALTER TABLE records ADD COLUMN value TEXT;"),
        ),
    )
    with pytest.raises(MigrationError, match="newer than"):
        apply_migrations(
            connection,
            (Migration(1, "first", "CREATE TABLE records (id INTEGER);"),),
        )


def test_rejects_nested_transaction_to_avoid_partial_ownership() -> None:
    connection = _connection()
    connection.execute("BEGIN")
    with pytest.raises(MigrationError, match="outside a transaction"):
        apply_migrations(
            connection,
            (Migration(1, "first", "CREATE TABLE records (id INTEGER);"),),
        )
    connection.rollback()
