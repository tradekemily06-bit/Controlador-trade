from __future__ import annotations

from pathlib import Path

from security.postgres_schema_migrations import PostgresMigration


def complete_tenant_subject_rls_migration() -> PostgresMigration:
    """Load the reviewed SQL migration as one transaction-scoped PostgreSQL script.

    Psycopg executes this parameter-free script through the simple-query path,
    preserving DO blocks and function bodies without unsafe semicolon splitting.
    """
    sql_path = (
        Path(__file__).resolve().parents[1]
        / "storage"
        / "migrations"
        / "0003_complete_tenant_subject_rls.sql"
    )
    try:
        script = sql_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            "complete tenant+subject RLS migration file is missing from the deployment"
        ) from exc
    if not script.strip():
        raise RuntimeError("complete tenant+subject RLS migration is empty")
    return PostgresMigration(
        version=20,
        name="complete_tenant_subject_rls",
        statements=(script,),
    )
