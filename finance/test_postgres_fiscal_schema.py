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

def test_postgres_repository_adapters_use_real_rls_scoped_repositories(tmp_path, monkeypatch) -> None:
    from datetime import date

    from finance.fiscal_repository_factory import build_fiscal_repositories

    migration = (
        Path(__file__).parent / "postgres_migrations"
        / "0001_fiscal_relational_schema.sql"
    ).read_text(encoding="utf-8")
    suffix = uuid.uuid4().hex[:12]
    schema_name = f"fiscal_adapter_{suffix}"
    runtime_role = f"fiscal_adapter_role_{suffix}"
    password = uuid.uuid4().hex
    admin = psycopg.connect(DSN, autocommit=True)
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
            cur.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(runtime_role), sql.Literal(password)
                )
            )
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema_name)))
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

        def connection_factory():
            return psycopg.connect(
                DSN,
                user=runtime_role,
                password=password,
                options=f"-c search_path={schema_name}",
            )

        connection_factory.shared_database = True
        connection_factory.production_durable = True

        monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "postgres-adapter-integration-test")
        sqlite_fallback_path = tmp_path / "must-not-create.sqlite3"
        repositories = build_fiscal_repositories(
            "postgresql", sqlite_fallback_path, connection_factory=connection_factory
        )
        owner_a = repositories.owner_id
        owner_b = "tenant:" + ("b" * 64)
        today = date.today().isoformat()

        reserve = repositories.reserve
        foreign = repositories.foreign_pending
        domestic = repositories.domestic_pending
        assert repositories.backend == "postgresql"
        assert not sqlite_fallback_path.exists()

        reserve.update_rate(owner_a, "BR_DAY_TRADE", 20)
        entry = reserve.record_realized_result(
            owner_a,
            {"category": "BR_DAY_TRADE", "realized_result_brl": 1000,
             "reference": "pg-adapter-reserve-1", "occurred_on": today},
        )
        assert entry["reserve_amount_brl"] == 200.0
        assert reserve.summary(owner_a)["periods"]["day"]["entries"] == 1
        assert reserve.summary(owner_b)["periods"]["day"]["entries"] == 0

        foreign_item = foreign.add(
            owner_a,
            {"reference": "pg-adapter-foreign-1", "original_amount": 10,
             "original_currency": "USD", "instrument": "ETF", "jurisdiction": "US",
             "occurred_on": today},
        )
        assert foreign_item["status"] == "PENDING_CLASSIFICATION"
        assert foreign.list_pending(owner_a)["total"] == 1
        assert foreign.list_pending(owner_b)["total"] == 0

        domestic_item = domestic.add(
            owner_a,
            {"reference": "pg-adapter-domestic-1", "instrument": "WIN",
             "occurred_on": today},
        )
        assert domestic_item["status"] == "PENDING_CLASSIFICATION"
        assert domestic.list_pending(owner_a)["total"] == 1
        assert domestic.list_pending(owner_b)["total"] == 0
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(runtime_role)))
        admin.close()

def test_fiscal_snapshot_import_is_atomic_idempotent_and_reconciled(tmp_path) -> None:
    from datetime import date

    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
    from finance.fiscal_migration import export_fiscal_sources, import_fiscal_sources
    from finance.fiscal_pending_queue import FiscalPendingQueue
    from finance.fiscal_reserve import FiscalReserve
    from finance.fiscal_schema import migrate_fiscal_schema
    from finance.postgres_fiscal_repositories import (
        PostgresFiscalDomesticPendingQueue,
        PostgresFiscalPendingQueue,
        PostgresFiscalReserve,
    )

    migration = (
        Path(__file__).parent / "postgres_migrations"
        / "0001_fiscal_relational_schema.sql"
    ).read_text(encoding="utf-8")
    suffix = uuid.uuid4().hex[:12]
    schema_name = f"fiscal_import_{suffix}"
    runtime_role = f"fiscal_import_role_{suffix}"
    password = uuid.uuid4().hex
    admin = psycopg.connect(DSN, autocommit=True)
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
            cur.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(runtime_role), sql.Literal(password)
                )
            )
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema_name)))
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

        def connection_factory():
            return psycopg.connect(
                DSN,
                user=runtime_role,
                password=password,
                options=f"-c search_path={schema_name}",
            )

        connection_factory.shared_database = True
        connection_factory.production_durable = True
        owner_id = "tenant:" + ("d" * 64)
        source_database = tmp_path / "source-fiscal.sqlite3"
        migrate_fiscal_schema(str(source_database), trusted_owner_id=owner_id)
        source_reserve = FiscalReserve(str(source_database))
        source_foreign = FiscalPendingQueue(str(source_database))
        source_domestic = FiscalDomesticPendingQueue(str(source_database))
        today = date.today().isoformat()

        source_reserve.update_rate(owner_id, "BR_DAY_TRADE", 18)
        source_reserve.record_realized_result(
            owner_id,
            {"category": "BR_DAY_TRADE", "realized_result_brl": 250,
             "reference": "import-reserve-1", "occurred_on": today},
        )
        source_foreign.add(
            owner_id,
            {"reference": "import-foreign-1", "original_amount": 20,
             "original_currency": "EUR", "instrument": "ETF", "jurisdiction": "EU",
             "occurred_on": today},
        )
        source_domestic.add(
            owner_id,
            {"reference": "import-domestic-1", "instrument": "WIN",
             "occurred_on": today},
        )
        source_manifest = export_fiscal_sources(
            source_database, tmp_path / "empty-tenant-fiscal"
        )
        snapshot = source_manifest["snapshots"][0]

        first = import_fiscal_sources(
            source_manifest, connection_factory=connection_factory
        )
        second = import_fiscal_sources(
            source_manifest, connection_factory=connection_factory
        )
        assert first["status"] == "ALL_OWNERS_IMPORTED_AND_RECONCILED"
        assert first["manifest_sha256"] == second["manifest_sha256"]
        assert first["owner_count"] == 1
        assert first["receipts"][0]["idempotent"] is True
        assert first["receipts"][0]["tables"]["fiscal_reserve_entries"]["row_count"] == 1

        with connection_factory() as receipt_connection:
            with receipt_connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.fiscal_owner_id', %s, true)", (owner_id,)
                )
                cursor.execute(
                    "SELECT COUNT(*) FROM fiscal_migration_import_receipts "
                    "WHERE owner_id = %s AND source_snapshot_sha256 = %s",
                    (owner_id, snapshot["snapshot_sha256"]),
                )
                assert cursor.fetchone()[0] == 1
                with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                    cursor.execute(
                        "UPDATE fiscal_migration_import_receipts SET source_kind='shared' "
                        "WHERE owner_id = %s AND source_snapshot_sha256 = %s",
                        (owner_id, snapshot["snapshot_sha256"]),
                    )
                receipt_connection.rollback()

        target_repositories = (
            PostgresFiscalReserve(connection_factory),
            PostgresFiscalPendingQueue(connection_factory),
            PostgresFiscalDomesticPendingQueue(connection_factory),
        )
        for repository in target_repositories:
            repository.initialize_schema()
        target_reserve, target_foreign, target_domestic = target_repositories
        assert target_reserve.summary(owner_id)["periods"]["day"]["entries"] == 1
        assert target_foreign.list_pending(owner_id)["total"] == 1
        assert target_domestic.list_pending(owner_id)["total"] == 1
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(runtime_role)))
        admin.close()
