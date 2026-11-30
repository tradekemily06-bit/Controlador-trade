"""Versioned, checksum-verified SQLite schema migration runner.

This is a local SQLite migration primitive. It does not provision PostgreSQL,
migrate existing domain databases, or establish production readiness.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import sqlite3
from typing import Iterable


_MIGRATION_TABLE = "controlador_schema_migrations"


class MigrationError(RuntimeError):
    """Raised when migration history is missing, altered, or unsafe."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("migration version must be a positive integer")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 160:
            raise ValueError("migration name must contain 1 to 160 characters")
        if not isinstance(self.sql, str) or not self.sql.strip():
            raise ValueError("migration SQL is required")
        if "\x00" in self.name or "\x00" in self.sql:
            raise ValueError("migration values cannot contain NUL bytes")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def _validated_migrations(migrations: Iterable[Migration]) -> tuple[Migration, ...]:
    items = tuple(migrations)
    if any(not isinstance(item, Migration) for item in items):
        raise TypeError("all migrations must be Migration instances")
    versions = [item.version for item in items]
    if versions != sorted(versions) or len(versions) != len(set(versions)):
        raise MigrationError("migration versions must be unique and strictly increasing")
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError("migration history must be complete from version 1")
    return items


def _execute_sql_batch(connection: sqlite3.Connection, sql: str) -> None:
    """Execute complete SQL statements without executescript's implicit commits.

    Scan character-by-character so multiple statements on one line are handled
    without using executescript (which may implicitly commit an open transaction).
    SQLite's own completeness parser remains responsible for quoted strings,
    comments, and trigger bodies containing internal semicolons.
    """
    pending: list[str] = []
    for character in sql:
        pending.append(character)
        if character == ";":
            candidate = "".join(pending)
            if sqlite3.complete_statement(candidate):
                statement = candidate.strip()
                if statement:
                    connection.execute(statement)
                pending.clear()
    remainder = "".join(pending).strip()
    if remainder:
        if sqlite3.complete_statement(remainder):
            connection.execute(remainder)
        else:
            raise MigrationError("migration contains an incomplete SQL statement")


def _ensure_history_table(connection: sqlite3.Connection) -> None:
    existing = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (_MIGRATION_TABLE,),
    ).fetchone()
    if existing:
        columns = {
            str(row[1]) for row in connection.execute(
                f'PRAGMA table_info("{_MIGRATION_TABLE}")'
            ).fetchall()
        }
        expected = {"version", "name", "checksum", "applied_at"}
        if columns != expected:
            raise MigrationError("migration history table has an incompatible schema")
        return
    connection.execute(
        f"""
        CREATE TABLE "{_MIGRATION_TABLE}" (
            version INTEGER PRIMARY KEY CHECK(version > 0),
            name TEXT NOT NULL,
            checksum TEXT NOT NULL CHECK(length(checksum) = 64),
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: Iterable[Migration],
) -> int:
    """Apply pending migrations atomically and return the resulting version.

    The caller owns the connection. The runner takes a SQLite write lock before
    reading history, so independent processes cannot apply the same version
    concurrently. Every migration and its history row commit together.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be a sqlite3.Connection")
    if connection.in_transaction:
        raise MigrationError("migration runner requires a connection outside a transaction")
    items = _validated_migrations(migrations)

    connection.execute("BEGIN IMMEDIATE")
    try:
        _ensure_history_table(connection)
        rows = connection.execute(
            f'SELECT version, name, checksum FROM "{_MIGRATION_TABLE}" ORDER BY version'
        ).fetchall()
        applied = {int(row[0]): (str(row[1]), str(row[2])) for row in rows}
        if sorted(applied) != list(range(1, len(applied) + 1)):
            raise MigrationError("stored migration history contains a version gap")
        if applied and max(applied) > len(items):
            raise MigrationError("database schema is newer than the supplied migration history")

        for migration in items:
            stored = applied.get(migration.version)
            if stored is not None:
                if stored != (migration.name, migration.checksum):
                    raise MigrationError(
                        f"migration history mismatch at version {migration.version}"
                    )
                continue
            _execute_sql_batch(connection, migration.sql)
            connection.execute(
                f"""
                INSERT INTO "{_MIGRATION_TABLE}" (version, name, checksum)
                VALUES (?, ?, ?)
                """,
                (migration.version, migration.name, migration.checksum),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return len(items)


def current_schema_version(connection: sqlite3.Connection) -> int:
    """Return the recorded version, or zero when no migration history exists."""
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be a sqlite3.Connection")
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (_MIGRATION_TABLE,),
    ).fetchone()
    if not exists:
        return 0
    row = connection.execute(
        f'SELECT MAX(version) FROM "{_MIGRATION_TABLE}"'
    ).fetchone()
    return 0 if row is None or row[0] is None else int(row[0])
