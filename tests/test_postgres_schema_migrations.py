from __future__ import annotations

import pytest

from security.postgres_schema_migrations import (
    PostgresMigration,
    PostgresMigrationError,
    _validate,
)


def _migration(version: int) -> PostgresMigration:
    return PostgresMigration(
        version=version,
        name=f"migration_{version}",
        statements=("SELECT 1",),
    )


def test_validate_sorts_composed_migrations_by_version() -> None:
    validated = _validate((_migration(3), _migration(1), _migration(2)))

    assert [migration.version for migration in validated] == [1, 2, 3]


def test_validate_rejects_duplicate_migration_versions() -> None:
    with pytest.raises(PostgresMigrationError, match="unique and complete"):
        _validate((_migration(1), _migration(2), _migration(2)))


def test_validate_rejects_migration_version_gaps() -> None:
    with pytest.raises(PostgresMigrationError, match="unique and complete"):
        _validate((_migration(1), _migration(3)))
