from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from uuid import uuid4

_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from analysis.news_evidence_corroboration import NewsEvidenceRecord, SQLiteNewsEvidenceStore
from analysis.news_evidence_sqlite_postgres_migration import NewsEvidenceSQLitePostgresMigrator
from analysis.postgres_news_evidence_store import PostgresNewsEvidenceStore
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLNewsEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_news_evidence_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        PostgresTenantStorage(self.factory).initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    @staticmethod
    def _record(evidence_id, source_id="official", *, title="US inflation report"):
        published = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        ingested = datetime(2026, 11, 30, 12, 1, tzinfo=timezone.utc)
        return NewsEvidenceRecord(
            evidence_id=evidence_id,
            source_id=source_id,
            source_tier="OFFICIAL_PRIMARY",
            source_host="example.gov",
            title=title,
            url="https://example.gov/news",
            published_at=published,
            ingested_at=ingested,
            event_categories=("INFLATION",),
            affected_assets=("USD",),
            fingerprint=evidence_id,
            fact_status="UNVERIFIED_REPORT",
            corroboration_status="SINGLE_SOURCE",
            corroborating_source_ids=(),
            limitations=("headline_only", "not_fact_confirmation"),
            summary=None,
        )

    def test_owner_scoped_store_and_migration_are_append_only_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "news-evidence.sqlite3")
            owner_store = SQLiteNewsEvidenceStore(source_path, tenant_id="tenant-a", subject_id="subject-a")
            other_store = SQLiteNewsEvidenceStore(source_path, tenant_id="tenant-b", subject_id="subject-a")
            owner_store.initialize_schema()
            other_store.initialize_schema()
            self.assertTrue(owner_store.append(self._record("evidence-a")))
            self.assertTrue(other_store.append(self._record("evidence-b")))
            migrator = NewsEvidenceSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "news.snapshot.json")
            manifest = migrator.export_snapshot(
                TenantContext("tenant-a", "subject-a"),
                snapshot,
            )
            self.assertEqual(manifest["record_count"], 1)
            context = TenantContext("tenant-a", "subject-a")
            first = migrator.import_snapshot(context, snapshot, manifest)
            second = migrator.import_snapshot(context, snapshot, manifest)
            self.assertEqual(first["records_inserted"], 1)
            self.assertEqual(second["records_inserted"], 0)
            self.assertEqual(second["records_unchanged"], 1)
            postgres_store = PostgresNewsEvidenceStore(
                self.factory, tenant_id="tenant-a", subject_id="subject-a"
            )
            postgres_store.initialize_schema()
            loaded = postgres_store.load(limit=10)
            self.assertEqual([item.evidence_id for item in loaded], ["evidence-a"])
            self.assertFalse(postgres_store.append(self._record("evidence-a")))
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM controlador_tenant_news_evidence WHERE tenant_id=%s",
                                   ("tenant-b",))
                    self.assertEqual(cursor.fetchone()[0], 0)
                    with self.assertRaises(Exception):
                        cursor.execute("UPDATE controlador_tenant_news_evidence SET source_id='changed' WHERE tenant_id=%s",
                                       ("tenant-a",))
                    connection.rollback()

    def test_conflicting_existing_evidence_rolls_back_import(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "news-evidence.sqlite3")
            source = SQLiteNewsEvidenceStore(source_path, tenant_id="tenant-conflict", subject_id="subject-c")
            source.initialize_schema()
            source.append(self._record("evidence-conflict", title="Original headline"))
            context = TenantContext("tenant-conflict", "subject-c")
            migrator = NewsEvidenceSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "news.snapshot.json")
            manifest = migrator.export_snapshot(context, snapshot)
            postgres = PostgresNewsEvidenceStore(
                self.factory, tenant_id=context.tenant_id, subject_id=context.subject_id
            )
            postgres.initialize_schema()
            conflicting = self._record("evidence-conflict", title="Conflicting headline")
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_tenant_news_evidence
                        (tenant_id,subject_id,evidence_id,source_id,fingerprint,published_at,ingested_at,payload_json)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                        (context.tenant_id, context.subject_id, conflicting.evidence_id,
                         conflicting.source_id, "different-fingerprint", conflicting.published_at,
                         conflicting.ingested_at, json.dumps(conflicting.to_dict())),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "news evidence conflict"):
                migrator.import_snapshot(context, snapshot, manifest)
