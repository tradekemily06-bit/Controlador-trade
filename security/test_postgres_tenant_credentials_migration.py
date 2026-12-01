from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from integration.tenant_credentials_sqlite_postgres_migration import TenantCredentialsSQLitePostgresMigrator
from integration.tenant_oauth_state_vault import SQLiteTenantOAuthStateStorage
from integration.tenant_oauth_token_vault import SQLiteTenantOAuthTokenStorage
from integration.tenant_mt5_relay_onboarding import SQLiteTenantMT5RelayTokenStorage
from integration.tenant_tradingview_webhook_vault import SQLiteTenantTradingViewWebhookStorage
from integration.tenant_tradingview_alert_inbox import TenantTradingViewAlertInbox
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


class _Connections:
    def list_connections(self, context):
        return []


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLTenantCredentialsMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_credentials_migration_" + uuid4().hex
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

    def _sources(self, directory):
        paths = {
            "oauth_state": os.path.join(directory, "tenant-ctrader-oauth-state.sqlite3"),
            "oauth_tokens": os.path.join(directory, "tenant-ctrader-oauth-tokens.sqlite3"),
            "mt5_relay": os.path.join(directory, "tenant-mt5-relay-tokens.sqlite3"),
            "tv_webhook": os.path.join(directory, "tenant-tradingview-webhook-secrets.sqlite3"),
            "tv_alerts": os.path.join(directory, "tenant-tradingview-alerts.sqlite3"),
        }
        SQLiteTenantOAuthStateStorage(paths["oauth_state"])
        SQLiteTenantOAuthTokenStorage(paths["oauth_tokens"])
        SQLiteTenantMT5RelayTokenStorage(paths["mt5_relay"])
        SQLiteTenantTradingViewWebhookStorage(paths["tv_webhook"])
        TenantTradingViewAlertInbox(
            paths["tv_alerts"], _Connections(), lambda _context, _connection: "unused-secret"
        )
        return paths

    def _seed(self, paths, owner, other):
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(minutes=10)).isoformat()
        timestamp = now.isoformat()
        db = sqlite3.connect(paths["oauth_state"])
        db.execute(
            "INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,NULL)",
            ("1" * 64, owner.tenant_id, owner.subject_id, "c" * 32, "ctrader", expires),
        )
        db.execute(
            "INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,NULL)",
            ("2" * 64, other.tenant_id, other.subject_id, "d" * 32, "ctrader", expires),
        )
        db.commit()
        db.close()

        db = sqlite3.connect(paths["oauth_tokens"])
        db.execute(
            "INSERT INTO tenant_oauth_tokens VALUES (?,?,?,?,?,?,?,?,?,NULL)",
            (owner.tenant_id, owner.subject_id, "c" * 32, "ctrader", "kms-key-1",
             "Y2lwaGVydGV4dA==", expires, '["read","trade"]', timestamp),
        )
        db.commit()
        db.close()

        db = sqlite3.connect(paths["mt5_relay"])
        db.execute(
            "INSERT INTO tenant_mt5_relay_tokens (token_hash,tenant_id,subject_id,connection_id,source_id,created_at,revoked) VALUES (?,?,?,?,?,?,?)",
            ("3" * 64, owner.tenant_id, owner.subject_id, "e" * 32, "mt5-source", timestamp, 0),
        )
        db.commit()
        db.close()

        db = sqlite3.connect(paths["tv_webhook"])
        db.execute(
            "INSERT INTO tenant_tradingview_webhook_secrets VALUES (?,?,?, ?,?)",
            ("4" * 64, owner.tenant_id, owner.subject_id, "f" * 32, 0),
        )
        db.commit()
        db.close()

        db = sqlite3.connect(paths["tv_alerts"])
        db.execute(
            "INSERT INTO tenant_tradingview_alert_events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (owner.tenant_id, owner.subject_id, "f" * 32, "event_0001", "EURUSD", "5m",
             "BUY", 1.1025, timestamp, timestamp,
             json.dumps({"ticker":"EURUSD","interval":"5m","action":"BUY"},separators=(",",":"))),
        )
        db.commit()
        db.close()

    def test_credentials_and_alerts_import_idempotently_without_plaintext_secrets(self):
        owner = TenantContext("credentials-tenant-a", "subject-a")
        other = TenantContext("credentials-tenant-b", "subject-a")
        with tempfile.TemporaryDirectory() as directory:
            paths = self._sources(directory)
            self._seed(paths, owner, other)
            migrator = TenantCredentialsSQLitePostgresMigrator(paths, self.factory)
            snapshot = os.path.join(directory, "credentials.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            self.assertTrue(manifest["ciphertext_copied_without_decryption"])
            self.assertFalse(manifest["raw_secrets_exported"])
            self.assertEqual(manifest["row_counts"]["tenant_oauth_states"], 1)
            first = migrator.import_snapshot(owner, snapshot, manifest)
            second = migrator.import_snapshot(owner, snapshot, manifest)
            self.assertEqual(first["tables"]["tenant_oauth_tokens"]["inserted"], 1)
            self.assertEqual(second["tables"]["tenant_oauth_tokens"]["inserted"], 0)
            self.assertEqual(second["tables"]["tenant_oauth_tokens"]["unchanged"], 1)
            self.assertTrue(second["reconciliation_passed"])
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT ciphertext_b64 FROM controlador_tenant_oauth_tokens WHERE tenant_id=%s AND subject_id=%s",
                        (owner.tenant_id, owner.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], "Y2lwaGVydGV4dA==")
                    cursor.execute(
                        "SELECT count(*) FROM controlador_tenant_oauth_states WHERE tenant_id=%s AND subject_id=%s",
                        (other.tenant_id, other.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], 0)
                    cursor.execute(
                        "SELECT payload_json FROM controlador_tenant_tradingview_alert_events WHERE tenant_id=%s AND subject_id=%s",
                        (owner.tenant_id, owner.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0]["action"], "BUY")
            self.assertTrue(all(os.path.isfile(path) for path in paths.values()))

    def test_credential_conflict_rolls_back_prior_table_inserts(self):
        owner = TenantContext("credentials-tenant-conflict", "subject-c")
        other = TenantContext("credentials-other", "subject-c")
        with tempfile.TemporaryDirectory() as directory:
            paths = self._sources(directory)
            self._seed(paths, owner, other)
            migrator = TenantCredentialsSQLitePostgresMigrator(paths, self.factory)
            snapshot = os.path.join(directory, "credentials.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "INSERT INTO controlador_tenant_tradingview_webhook_secrets "
                        "(secret_hash,tenant_id,subject_id,connection_id,revoked) VALUES (%s,%s,%s,%s,%s)",
                        ("4" * 64, owner.tenant_id, owner.subject_id, "f" * 32, True),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "credential conflict"):
                migrator.import_snapshot(owner, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM controlador_tenant_oauth_tokens WHERE tenant_id=%s AND subject_id=%s",
                        (owner.tenant_id, owner.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], 0)
