from __future__ import annotations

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
from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
from integration.tenant_news_evidence_sqlite_postgres_migration import TenantNewsEvidenceSQLitePostgresMigrator
from security.tenant_context import TenantContext
from security.postgres_tenant_storage import PostgresTenantStorage


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLTenantNewsEvidenceMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_news_migration_" + uuid4().hex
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
    def _record(evidence_id, *, title="US CPI"):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        return NewsEvidenceRecord(
            evidence_id=evidence_id,
            source_id="BLS",
            source_tier="OFFICIAL_PRIMARY",
            source_host="www.bls.gov",
            title=title,
            url="https://www.bls.gov/news.release/cpi.htm",
            published_at=now,
            ingested_at=now,
            event_categories=("INFLATION",),
            affected_assets=("USD","EURUSD"),
            fingerprint=evidence_id[-1] * 64,
            fact_status="UNVERIFIED_REPORT",
            corroboration_status="SINGLE_SOURCE",
            corroborating_source_ids=(),
            limitations=("single primary source",),
            summary="Consumer price data release",
        )

    def test_news_evidence_imports_idempotently_and_runtime_store_reads_it(self):
        owner = ("news-tenant-a", "subject-a")
        other = ("news-tenant-b", "subject-a")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "news-evidence.sqlite3")
            source = SQLiteNewsEvidenceStore(path, tenant_id=owner[0], subject_id=owner[1])
            source.initialize_schema()
            source.append(self._record("evidence-0001"))
            other_store = SQLiteNewsEvidenceStore(path, tenant_id=other[0], subject_id=other[1])
            other_store.initialize_schema()
            other_store.append(self._record("evidence-other"))
            migrator = TenantNewsEvidenceSQLitePostgresMigrator(path, self.factory)
            snapshot = os.path.join(directory, "news.snapshot.json")
            manifest = migrator.export_snapshot(
                TenantContext(*owner),
                snapshot,
            )
            self.assertEqual(manifest["evidence_count"], 1)
            context = __import__("security.tenant_context", fromlist=["TenantContext"]).TenantContext(*owner)
            first = migrator.import_snapshot(context, snapshot, manifest)
            second = migrator.import_snapshot(context, snapshot, manifest)
            self.assertEqual(first["inserted"], 1)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["unchanged"], 1)
            runtime_store = PostgresNewsEvidenceStore(
                self.factory, tenant_id=owner[0], subject_id=owner[1]
            )
            runtime_store.initialize_schema()
            loaded = runtime_store.load()
            self.assertEqual([item.evidence_id for item in loaded], ["evidence-0001"])
            self.assertTrue(os.path.isfile(path))

    def test_news_evidence_conflict_rolls_back_prior_inserts(self):
        owner = ("news-tenant-conflict", "subject-c")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "news-evidence.sqlite3")
            source = SQLiteNewsEvidenceStore(path, tenant_id=owner[0], subject_id=owner[1])
            source.initialize_schema()
            source.append(self._record("evidence-a"))
            source.append(self._record("evidence-b", title="US CPI revised"))
            migrator = TenantNewsEvidenceSQLitePostgresMigrator(path, self.factory)
            context = __import__("security.tenant_context", fromlist=["TenantContext"]).TenantContext(*owner)
            snapshot = os.path.join(directory, "news.snapshot.json")
            manifest = migrator.export_snapshot(context, snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_tenant_news_evidence
                        (tenant_id,subject_id,evidence_id,source_id,fingerprint,published_at,ingested_at,payload_json)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                        (owner[0],owner[1],"evidence-b","BLS","b"*64,
                         datetime(2026,11,30,12,0,tzinfo=timezone.utc),
                         datetime(2026,11,30,12,0,tzinfo=timezone.utc),
                         '{"evidence_id":"evidence-b","source_id":"BLS","fingerprint":"different"}'),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "news evidence conflict"):
                migrator.import_snapshot(context, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM controlador_tenant_news_evidence WHERE tenant_id=%s AND subject_id=%s",
                        owner,
                    )
                    self.assertEqual(cursor.fetchone()[0], 1)
