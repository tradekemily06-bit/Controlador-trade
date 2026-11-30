"""Live PostgreSQL contract tests for the fiscal relational migration.

Set POSTGRES_TEST_DSN to a disposable PostgreSQL database. The test creates an
isolated schema and a non-owner runtime role, then exercises RLS, composite
ownership FKs, and append-only review triggers against the real server.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg import sql


DSN = os.environ.get("POSTGRES_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_TEST_DSN is not configured")


def test_fiscal_schema_enforces_tenant_rls_and_immutable_reviews() -> None:
    migration = (
        Path(__file__).parent / "postgres_migrations"
        / "0001_fiscal_relational_schema.sql"
    ).read_text(encoding="utf-8")
    suffix = uuid.uuid4().hex[:12]
    schema_name = f"fiscal_test_{suffix}"
    runtime_role = f"fiscal_runtime_{suffix}"
    admin = psycopg.connect(DSN, autocommit=True)
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(runtime_role)))
            cur.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema_name))
            )
            cur.execute(migration)
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema_name), sql.Identifier(runtime_role)
                )
            )
            cur.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}").format(
                    sql.Identifier(schema_name), sql.Identifier(runtime_role)
                )
            )
            cur.execute(
                """
                INSERT INTO fiscal_reserve_pending_domestic
                (pending_id, owner_id, reference, instrument, occurred_on, status, created_at)
                VALUES
                ('pending-a', 'tenant-a', 'same-ref', 'WIN', '2026-11-30',
                 'PENDING_CLASSIFICATION', CURRENT_TIMESTAMP),
                ('pending-b', 'tenant-b', 'same-ref', 'WIN', '2026-11-30',
                 'PENDING_CLASSIFICATION', CURRENT_TIMESTAMP)
                """
            )
            cur.execute(
                """
                INSERT INTO fiscal_domestic_pending_reviews
                (review_id, owner_id, pending_id, candidate_classification,
                 confirmed_jurisdiction, reviewer_name, reviewer_role,
                 professional_registration, evidence_reference, reviewed_on, created_at)
                VALUES ('review-a', 'tenant-a', 'pending-a', 'DAY_TRADE',
                        'BR', 'Reviewer', 'contador', 'REG-1', 'EVID-1',
                        '2026-11-30', CURRENT_TIMESTAMP)
                """
            )

        with psycopg.connect(DSN) as runtime:
            with runtime.cursor() as cur:
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema_name)))
                cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(runtime_role)))
                cur.execute("SELECT set_config('app.fiscal_owner_id', 'tenant-a', true)")
                cur.execute("SELECT pending_id FROM fiscal_reserve_pending_domestic ORDER BY pending_id")
                assert [row[0] for row in cur.fetchall()] == ["pending-a"]

                with pytest.raises(psycopg.errors.ForeignKeyViolation):
                    cur.execute(
                        """
                        INSERT INTO fiscal_domestic_pending_reviews
                        (review_id, owner_id, pending_id, candidate_classification,
                         confirmed_jurisdiction, reviewer_name, reviewer_role,
                         professional_registration, evidence_reference, reviewed_on, created_at)
                        VALUES ('cross-owner-review', 'tenant-a', 'pending-b', 'DAY_TRADE',
                                'BR', 'Reviewer', 'contador', 'REG-1', 'EVID-2',
                                '2026-11-30', CURRENT_TIMESTAMP)
                        """
                    )
                runtime.rollback()

        with psycopg.connect(DSN) as runtime:
            with runtime.cursor() as cur:
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema_name)))
                cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(runtime_role)))
                cur.execute("SELECT set_config('app.fiscal_owner_id', 'tenant-a', true)")
                with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                    cur.execute(
                        "UPDATE fiscal_domestic_pending_reviews SET review_notes='tampered' WHERE review_id='review-a'"
                    )
                runtime.rollback()

    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(runtime_role)))
        admin.close()
