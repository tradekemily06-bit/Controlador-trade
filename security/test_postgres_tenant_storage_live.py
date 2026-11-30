from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg import sql

from security.postgres_tenant_storage import PostgresTenantStorage
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_state_migration import (
    export_tenant_state_database,
    import_tenant_state_snapshot,
)


DSN = os.environ.get("POSTGRES_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_TEST_DSN is not configured")


def test_postgres_tenant_storage_enforces_tenant_and_subject_rls(tmp_path) -> None:
    migration = (
        Path(__file__).parent / "postgres_migrations"
        / "0001_tenant_state.sql"
    ).read_text(encoding="utf-8")
    suffix = uuid.uuid4().hex[:12]
    schema_name = f"tenant_state_test_{suffix}"
    runtime_role = f"tenant_state_runtime_{suffix}"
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

        storage = PostgresTenantStorage(connection_factory)
        storage.initialize_schema()

        def unsafe_superuser_factory():
            return psycopg.connect(DSN, options=f"-c search_path={schema_name}")

        unsafe_superuser_factory.shared_database = True
        unsafe_superuser_factory.production_durable = True
        unsafe_storage = PostgresTenantStorage(unsafe_superuser_factory)
        with pytest.raises(RuntimeError, match="superuser|BYPASSRLS|proprietário"):
            unsafe_storage.initialize_schema()
        assert unsafe_storage.ready_for_production is False

        context_a = TenantContext("tenant-a", "subject-a")
        context_b = TenantContext("tenant-b", "subject-a")
        context_c = TenantContext("tenant-a", "subject-c")

        storage.put(context_a, "preferences", {"theme": "dark"})
        storage.put(context_b, "preferences", {"theme": "light"})
        storage.put(context_c, "preferences", {"theme": "contrast"})

        assert storage.get(context_a, "preferences") == {"theme": "dark"}
        assert storage.get(context_b, "preferences") == {"theme": "light"}
        assert storage.get(context_c, "preferences") == {"theme": "contrast"}
        assert storage.get(TenantContext("tenant-b", "subject-b"), "preferences") is None

        source_database = tmp_path / "source-tenant-state.sqlite3"
        source_storage = SQLiteTenantStorage(source_database)
        import_context_a = TenantContext("tenant-import-a", "subject-import-a")
        import_context_b = TenantContext("tenant-import-b", "subject-import-b")
        import_context_c = TenantContext("tenant-import-a", "subject-import-c")
        source_storage.put(import_context_a, "preferences", {"theme": "dark", "density": 2})
        source_storage.put(import_context_b, "preferences", {"theme": "light"})
        source_storage.put(import_context_c, "preferences", [{"watch": "EURUSD"}])
        source_snapshot = export_tenant_state_database(source_database)
        first_import = import_tenant_state_snapshot(
            source_snapshot, connection_factory=connection_factory
        )
        second_import = import_tenant_state_snapshot(
            source_snapshot, connection_factory=connection_factory
        )
        assert first_import["status"] == "ALL_TENANT_SUBJECTS_IMPORTED_AND_RECONCILED"
        assert first_import["snapshot_sha256"] == second_import["snapshot_sha256"]
        assert first_import["tenant_subject_count"] == 3
        assert storage.get(import_context_a, "preferences") == {"theme": "dark", "density": 2}
        assert storage.get(import_context_b, "preferences") == {"theme": "light"}
        assert storage.get(import_context_c, "preferences") == [{"watch": "EURUSD"}]

        with connection_factory() as receipt_connection:
            with receipt_connection.cursor() as cur:
                cur.execute("SELECT set_config('app.tenant_id', %s, true)", (import_context_a.tenant_id,))
                cur.execute("SELECT set_config('app.subject_id', %s, true)", (import_context_a.subject_id,))
                cur.execute(
                    "SELECT COUNT(*) FROM controlador_tenant_state_import_receipts "
                    "WHERE tenant_id=%s AND subject_id=%s AND snapshot_sha256=%s",
                    (import_context_a.tenant_id, import_context_a.subject_id, source_snapshot["snapshot_sha256"]),
                )
                assert cur.fetchone()[0] == 1
                with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
                    cur.execute(
                        "UPDATE controlador_tenant_state_import_receipts SET manifest_json='{}'::jsonb "
                        "WHERE tenant_id=%s AND subject_id=%s AND snapshot_sha256=%s",
                        (import_context_a.tenant_id, import_context_a.subject_id, source_snapshot["snapshot_sha256"]),
                    )
                receipt_connection.rollback()

        assert storage.append_unique_list_item(
            context_a, "events", {"event_id": "one"}, unique_field="event_id", limit=10
        )
        assert not storage.append_unique_list_item(
            context_a, "events", {"event_id": "one"}, unique_field="event_id", limit=10
        )
        assert storage.append_unique_list_item(
            context_b, "events", {"event_id": "one"}, unique_field="event_id", limit=10
        )
        assert storage.get(context_a, "events") == [{"event_id": "one"}]
        assert storage.get(context_b, "events") == [{"event_id": "one"}]

        # Even a direct SQL statement cannot write another tenant/subject when
        # the server-side transaction context belongs to context A.
        with connection_factory() as runtime:
            with runtime.cursor() as cur:
                cur.execute("SELECT set_config('app.tenant_id', %s, true)", ("tenant-a",))
                cur.execute("SELECT set_config('app.subject_id', %s, true)", ("subject-a",))
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(
                        """
                        INSERT INTO controlador_tenant_state
                            (tenant_id, subject_id, key, value_json)
                        VALUES ('tenant-b', 'subject-a', 'forbidden', '{}'::jsonb)
                        """
                    )
                runtime.rollback()
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(runtime_role)))
        admin.close()
