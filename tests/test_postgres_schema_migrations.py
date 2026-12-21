from __future__ import annotations

import pytest

from security.postgres_schema_migrations import (
    PostgresMigration,
    PostgresMigrationError,
    _validate,
    apply_postgres_migrations,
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


def test_validate_rejects_duplicate_migration_names_even_with_different_versions() -> None:
    duplicate_name = PostgresMigration(
        version=2,
        name=" MIGRATION_1 ",
        statements=("SELECT 2",),
    )

    with pytest.raises(PostgresMigrationError, match="migration names must be unique"):
        _validate((_migration(1), duplicate_name))


def test_validate_rejects_migration_version_gaps() -> None:
    with pytest.raises(PostgresMigrationError, match="unique and complete"):
        _validate((_migration(1), _migration(3)))


@pytest.mark.parametrize(
    ("missing_attribute", "expected_message"),
    (
        ("shared_database", "shared PostgreSQL provider attestation"),
        ("schema_migrations_allowed", "explicit PostgreSQL schema migration permission"),
        ("production_durable", "production durability attestation"),
    ),
)
def test_migration_authority_gates_reject_before_opening_connection(
    missing_attribute: str,
    expected_message: str,
) -> None:
    connection_attempts: list[str] = []

    def connection_factory():
        connection_attempts.append("opened")
        raise AssertionError("connection must not be opened when a migration gate is missing")

    for attribute in ("shared_database", "schema_migrations_allowed", "production_durable"):
        setattr(connection_factory, attribute, attribute != missing_attribute)

    with pytest.raises(RuntimeError, match=expected_message):
        apply_postgres_migrations(connection_factory, (_migration(1),))

    assert connection_attempts == []


def test_migration_runner_rejects_unattested_factory_before_connection() -> None:
    connection_attempts: list[str] = []

    def connection_factory():
        connection_attempts.append("opened")
        raise AssertionError("unattested factory must never be called")

    with pytest.raises(RuntimeError, match="shared PostgreSQL provider attestation"):
        apply_postgres_migrations(connection_factory, (_migration(1),))

    assert connection_attempts == []

