from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Callable, Iterable

SCHEMA = "backup_control"
OWNER_ROLE = "controlador_backup_scheduler_owner"
HISTORY = "backup_control.schema_migrations"
LOCK_KEY = "controlador:backup-control:migrations"


class PostgresBackupControlMigrationError(RuntimeError):
    """Unsafe or inconsistent global backup-control migration state."""


@dataclass(frozen=True, slots=True)
class BackupControlMigration:
    version: int
    name: str
    statements: tuple[str, ...]

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("backup-control migration version must be positive")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 160:
            raise ValueError("backup-control migration name must contain 1 to 160 characters")
        if not isinstance(self.statements, tuple) or not self.statements:
            raise ValueError("backup-control migration statements must be a non-empty tuple")
        if any(not isinstance(sql, str) or not sql.strip() for sql in self.statements):
            raise ValueError("backup-control migration statements must be non-empty SQL")

    @property
    def checksum(self) -> str:
        canonical = "\n;\n".join(sql.strip() for sql in self.statements)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate(migrations: Iterable[BackupControlMigration]) -> tuple[BackupControlMigration, ...]:
    items = tuple(migrations)
    if any(not isinstance(item, BackupControlMigration) for item in items):
        raise TypeError("all migrations must be BackupControlMigration instances")
    versions = [item.version for item in items]
    if versions != sorted(versions) or versions != list(range(1, len(versions) + 1)):
        raise PostgresBackupControlMigrationError("backup-control versions must be complete from version 1")
    return items


def apply_backup_control_migrations(
    connection_factory: Callable[[], Any],
    migrations: Iterable[BackupControlMigration],
) -> int:
    """Apply global backup-control migrations using a pre-provisioned owner role.

    The operator must provision the schema, owner role, and migration-login
    membership separately. This function never creates roles or memberships.
    """
    if not callable(connection_factory):
        raise TypeError("connection_factory must be callable")
    if getattr(connection_factory, "shared_database", False) is not True:
        raise RuntimeError("shared PostgreSQL provider attestation is required")
    if getattr(connection_factory, "backup_control_migrations_allowed", False) is not True:
        raise RuntimeError("backup-control migration authority is required")
    items = _validate(migrations)
    connection = connection_factory()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            SELECT owner_role.rolname
            FROM pg_namespace AS schema
            JOIN pg_roles AS owner_role ON owner_role.oid = schema.nspowner
            WHERE schema.nspname = %s
            """,
            (SCHEMA,),
        )
        owner = cursor.fetchone()
        if not owner or owner[0] != OWNER_ROLE:
            raise PostgresBackupControlMigrationError(
                "backup_control schema must exist and be owned by controlador_backup_scheduler_owner"
            )
        cursor.execute("SET LOCAL ROLE controlador_backup_scheduler_owner")
        cursor.execute("SET LOCAL search_path TO backup_control, pg_catalog")
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK_KEY,))
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS backup_control.schema_migrations (
                version INTEGER PRIMARY KEY CHECK (version > 0),
                name TEXT NOT NULL,
                checksum TEXT NOT NULL CHECK (length(checksum) = 64),
                applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cursor.execute(
            "SELECT version, name, checksum FROM backup_control.schema_migrations ORDER BY version"
        )
        rows = cursor.fetchall()
        applied = {int(row[0]): (str(row[1]), str(row[2])) for row in rows}
        if sorted(applied) != list(range(1, len(applied) + 1)):
            raise PostgresBackupControlMigrationError("stored backup-control history contains a version gap")
        if applied and max(applied) > len(items):
            raise PostgresBackupControlMigrationError("backup-control schema is newer than supplied history")
        for migration in items:
            expected = (migration.name, migration.checksum)
            stored = applied.get(migration.version)
            if stored is not None:
                if stored != expected:
                    raise PostgresBackupControlMigrationError(
                        f"backup-control migration history mismatch at version {migration.version}"
                    )
                continue
            for statement in migration.statements:
                cursor.execute(statement)
            cursor.execute(
                """
                INSERT INTO backup_control.schema_migrations (version, name, checksum)
                VALUES (%s, %s, %s)
                """,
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
