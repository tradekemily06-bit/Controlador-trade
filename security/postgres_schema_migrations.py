from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Callable, Iterable


class PostgresMigrationError(RuntimeError):
    """Raised when PostgreSQL migration history is unsafe or inconsistent."""


@dataclass(frozen=True, slots=True)
class PostgresMigration:
    version: int
    name: str
    statements: tuple[str, ...]

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("migration version must be a positive integer")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 160:
            raise ValueError("migration name must contain 1 to 160 characters")
        if not isinstance(self.statements, tuple) or not self.statements:
            raise ValueError("migration statements must be a non-empty tuple")
        if any(not isinstance(sql, str) or not sql.strip() for sql in self.statements):
            raise ValueError("migration statements must be non-empty SQL strings")

    @property
    def checksum(self) -> str:
        canonical = "\n;\n".join(statement.strip() for statement in self.statements)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate(migrations: Iterable[PostgresMigration]) -> tuple[PostgresMigration, ...]:
    items = tuple(migrations)
    if any(not isinstance(item, PostgresMigration) for item in items):
        raise TypeError("all migrations must be PostgresMigration instances")
    items = tuple(sorted(items, key=lambda item: item.version))
    versions = [item.version for item in items]
    if len(versions) != len(set(versions)) or versions != list(range(1, len(versions) + 1)):
        raise PostgresMigrationError("migration versions must be unique and complete from version 1")
    names = [item.name.strip().casefold() for item in items]
    if len(names) != len(set(names)):
        raise PostgresMigrationError("migration names must be unique")
    return items


def apply_postgres_migrations(
    connection_factory: Callable[[], Any],
    migrations: Iterable[PostgresMigration],
) -> int:
    """Apply checksum-verified PostgreSQL migrations under one transaction lock.

    The factory must explicitly attest schema-migration authority as well as
    shared-database identity and production durability. Ordinary runtime
    factories are read-only and are rejected before opening a connection.
    Each migration plus its history row remains in one PostgreSQL transaction.
    """
    if not callable(connection_factory):
        raise TypeError("connection_factory must be callable")
    if getattr(connection_factory, "shared_database", False) is not True:
        raise RuntimeError("shared PostgreSQL provider attestation is required")
    if getattr(connection_factory, "schema_migrations_allowed", False) is not True:
        raise RuntimeError("explicit PostgreSQL schema migration permission is required")
    if getattr(connection_factory, "production_durable", False) is not True:
        raise RuntimeError("production durability attestation is required")
    items = _validate(migrations)
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            ("controlador:schema:migrations",),
        )
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS controlador_schema_migrations (
                version INTEGER PRIMARY KEY CHECK (version > 0),
                name TEXT NOT NULL,
                checksum TEXT NOT NULL CHECK (length(checksum) = 64),
                applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute(
            "SELECT version, name, checksum FROM controlador_schema_migrations ORDER BY version"
        )
        rows = cursor.fetchall()
        applied = {int(row[0]): (str(row[1]), str(row[2])) for row in rows}
        if sorted(applied) != list(range(1, len(applied) + 1)):
            raise PostgresMigrationError("stored migration history contains a version gap")
        if applied and max(applied) > len(items):
            raise PostgresMigrationError("database schema is newer than supplied migration history")
        for migration in items:
            expected = (migration.name, migration.checksum)
            stored = applied.get(migration.version)
            if stored is not None:
                if stored != expected:
                    raise PostgresMigrationError(
                        f"migration history mismatch at version {migration.version}"
                    )
                continue
            for statement in migration.statements:
                cursor.execute(statement)
            cursor.execute(
                "INSERT INTO controlador_schema_migrations (version, name, checksum) "
                "VALUES (%s, %s, %s)",
                (migration.version, migration.name, migration.checksum),
            )
        connection.commit()
        return len(items)
    except Exception:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()
