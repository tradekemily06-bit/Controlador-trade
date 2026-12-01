from __future__ import annotations

import os
import tempfile
import unittest
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from assistant.conversation_store import AssistantConversationStore
from assistant.postgres_conversation_store import PostgresAssistantConversationStore
from assistant.legacy_conversation_postgres_migration import LegacyAssistantConversationMigrator
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLLegacyConversationMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_conversation_migration_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_POSTGRES_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        PostgresTenantStorage(self.factory).initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def test_owner_scoped_import_is_idempotent_and_preserves_sqlite_source(self):
        owner = TenantContext("migration-tenant-a", "legacy-subject-a")
        other = TenantContext("migration-tenant-b", "legacy-subject-a")
        with tempfile.TemporaryDirectory() as directory:
            sqlite_path = os.path.join(directory, "assistant.sqlite3")
            source = AssistantConversationStore(sqlite_path)
            cid = source.append("legacy-subject-a", None, "user", "historical question",
                                idempotency_key="legacy-request:user")
            source.append("legacy-subject-a", cid, "assistant", "historical answer",
                          idempotency_key="legacy-request:assistant")
            source.append("different-subject", None, "user", "must not migrate")
            tenant_cid = source.append(owner, None, "user", "tenant-scoped SQLite history")
            source.append(other, None, "user", "other tenant must not migrate")
            migrator = LegacyAssistantConversationMigrator(sqlite_path, self.factory)
            snapshot = os.path.join(directory, "conversations.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            self.assertEqual(manifest["conversation_count"], 2)
            self.assertEqual(manifest["message_count"], 3)

            first = migrator.import_snapshot(owner, snapshot, manifest)
            second = migrator.import_snapshot(owner, snapshot, manifest)
            self.assertEqual(first["messages_inserted"], 3)
            self.assertEqual(second["messages_inserted"], 0)
            self.assertEqual(second["messages_unchanged"], 3)
            self.assertTrue(second["reconciliation_passed"])

            from assistant.tenant_bound_postgres_conversation_store import TenantBoundPostgresAssistantConversationStore
            tenant_a = TenantBoundPostgresAssistantConversationStore(self.factory, owner)
            tenant_a.initialize_schema()
            tenant_b = TenantBoundPostgresAssistantConversationStore(self.factory, other)
            tenant_b.initialize_schema()
            self.assertEqual(
                [item["content"] for item in tenant_a.history(owner.subject_id, cid)],
                ["historical question", "historical answer"],
            )
            # The runtime's shared PostgreSQL store must derive the same
            # owner digest when passed the trusted TenantContext object.
            runtime_store = PostgresAssistantConversationStore(self.factory)
            runtime_store.initialize_schema()
            self.assertEqual(
                [item["content"] for item in runtime_store.history(owner, cid)],
                ["historical question", "historical answer"],
            )
            self.assertEqual(len(runtime_store.list(owner)), 2)
            self.assertEqual(runtime_store.history(owner, tenant_cid)[0]["content"], "tenant-scoped SQLite history")
            self.assertEqual(runtime_store.list(other), [])
            self.assertEqual(tenant_b.list(other.subject_id), [])
            self.assertTrue(os.path.isfile(sqlite_path))
            self.assertTrue(os.path.isfile(snapshot))

    def test_conflict_rolls_back_all_imported_conversations(self):
        owner = TenantContext("migration-tenant-conflict", "legacy-subject")
        with tempfile.TemporaryDirectory() as directory:
            sqlite_path = os.path.join(directory, "assistant.sqlite3")
            source = AssistantConversationStore(sqlite_path)
            first_id = source.append("legacy-subject", None, "user", "first conversation")
            second_id = source.append("legacy-subject", None, "user", "second conversation")
            conflict_id = max(first_id, second_id)
            non_conflict_id = min(first_id, second_id)
            migrator = LegacyAssistantConversationMigrator(sqlite_path, self.factory)
            snapshot = os.path.join(directory, "snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            owner_hash = __import__("hashlib").sha256(
                __import__("json").dumps(
                    [owner.tenant_id, owner.subject_id], ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO controlador_assistant_conversations(id,owner,title) VALUES (%s,%s,%s)",
                        (conflict_id, owner_hash, "conflicting title"),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "conversation conflict"):
                migrator.import_snapshot(owner, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT id FROM controlador_assistant_conversations WHERE owner=%s ORDER BY id",
                        (owner_hash,),
                    )
                    ids = [row[0] for row in cursor.fetchall()]
            self.assertEqual(ids, [conflict_id])
            self.assertNotIn(non_conflict_id, ids)
