from __future__ import annotations

"""Adversarial PostgreSQL 16 tests using non-owner, non-BYPASSRLS logins.

These tests are intentionally opt-in and require a disposable PostgreSQL database
whose test administrator can CREATE ROLE. They never connect to production.
"""

import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from uuid import uuid4

try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover - optional integration dependency
    psycopg = None
    sql = None

from security.postgres_schema_migrations import PostgresMigrationError
from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
from security.postgres_tenant_storage import PostgresTenantStorage
from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    postgres_tenant_assertion_scope,
    postgres_tenant_task_scope,
)
from security.tenant_context import TenantContext


_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
_SECRET = bytes.fromhex(
    os.getenv(
        "CONTROLADOR_TEST_RLS_SECRET_HEX",
        "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff",
    )
)


@unittest.skipUnless(_DSN and psycopg is not None, "requires disposable PostgreSQL 16 and psycopg")
class PostgreSQLRestrictedRLSIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.schema = "ct_rls_" + uuid4().hex
        self.admin = psycopg.connect(_DSN)
        self.admin.autocommit = True
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))

        self.addCleanup(self._cleanup)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(
                    _DSN,
                    options=f"-c search_path={self.schema},public",
                )

        self.factory = Factory()
        self.storage = PostgresTenantStorage(self.factory)
        self.storage.initialize_schema()

        self.key_id = "ci-" + uuid4().hex[:24]
        self.signer = PostgresTenantAssertionSigner(
            key_id=self.key_id,
            secret=_SECRET,
            audience="controlador-postgres-rls",
            issuer="https://identity.example",
            ttl_seconds=60,
        )
        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
                VALUES (%s, %s, %s, TRUE)
                """,
                (self.key_id, _SECRET, "https://identity.example"),
            )

        suffix = uuid4().hex[:12]
        self.app_login = "ct_app_" + suffix
        self.worker_login = "ct_worker_" + suffix
        self.app_password = uuid4().hex
        self.worker_password = uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB "
                    "NOCREATEROLE NOREPLICATION INHERIT NOBYPASSRLS"
                ).format(
                    sql.Identifier(self.app_login),
                    sql.Literal(self.app_password),
                )
            )
            cursor.execute(
                sql.SQL("GRANT controlador_app TO {}").format(sql.Identifier(self.app_login))
            )
            cursor.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB "
                    "NOCREATEROLE NOREPLICATION INHERIT NOBYPASSRLS"
                ).format(
                    sql.Identifier(self.worker_login),
                    sql.Literal(self.worker_password),
                )
            )
            cursor.execute(
                sql.SQL("GRANT controlador_worker TO {}").format(sql.Identifier(self.worker_login))
            )

    def _cleanup(self):
        if getattr(self, "admin", None) is None:
            return
        with self.admin.cursor() as cursor:
            for role in (getattr(self, "app_login", None), getattr(self, "worker_login", None)):
                if role:
                    cursor.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
            if getattr(self, "key_id", None):
                cursor.execute(
                    "DELETE FROM security.rls_signing_keys WHERE key_id=%s",
                    (self.key_id,),
                )
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))
        self.admin.close()

    def _connect_as(self, role: str, password: str):
        return psycopg.connect(
            _DSN,
            user=role,
            password=password,
            options=f"-c search_path={self.schema},public",
        )

    def _assertion(self, tenant: str, subject: str, *, now: int | None = None) -> str:
        return self.signer.issue(tenant_id=tenant, subject_id=subject, now=now)

    def _signed_claims(self, claims: dict[str, object]) -> str:
        payload = base64.urlsafe_b64encode(
            json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).rstrip(b"=").decode("ascii")
        signature = hmac.new(_SECRET, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return payload + "." + signature

    @staticmethod
    def _scope(connection, assertion: str, statement: str, params=()):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                (assertion,),
            )
            cursor.execute(statement, params)
            return cursor.fetchall()

    def test_every_tenant_owned_table_has_forced_rls_and_restricted_owner(self):
        protected = (
            "controlador_tenant_state",
            "controlador_tenant_notification_outbox",
            "controlador_tenant_oauth_states",
            "controlador_tenant_oauth_tokens",
            "controlador_tenant_mt5_relay_tokens",
            "controlador_tenant_tradingview_webhook_secrets",
            "controlador_tenant_tradingview_alert_events",
            "controlador_tenant_signal_evidence",
            "controlador_tenant_signal_outcomes",
            "controlador_tenant_connection_timeframe_watch",
            "controlador_tenant_connection_timeframe_results",
            "controlador_tenant_connection_notification_outbox",
            "controlador_market_timeframe_watch_v2",
            "controlador_market_timeframe_results_v2",
            "controlador_tenant_news_evidence",
            "controlador_tenant_market_snapshots",
            "controlador_tenant_strategy_experiment_locks",
            "controlador_tenant_strategy_trials",
            "controlador_tenant_strategy_robustness_assessments",
            "controlador_tenant_operation_learning_locks",
            "controlador_tenant_operation_learning",
            "controlador_assistant_conversations",
            "controlador_assistant_messages",
            "controlador_fiscal_reserve_settings",
            "controlador_fiscal_reserve_entries",
            "controlador_fiscal_reserve_pending_foreign",
            "controlador_fiscal_pending_reviews",
            "controlador_fiscal_reserve_pending_domestic",
            "controlador_fiscal_domestic_pending_reviews",
            "controlador_tenant_connection_timeframe_processing_lease",
            "controlador_market_timeframe_processing_lease",
        )
        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                       pg_get_userbyid(c.relowner)
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=%s AND c.relname = ANY(%s)
                """,
                (self.schema, list(protected)),
            )
            rows = {row[0]: row[1:] for row in cursor.fetchall()}
        self.assertEqual(set(rows), set(protected))
        for table, (enabled, forced, owner) in rows.items():
            self.assertTrue(enabled, table)
            self.assertTrue(forced, table)
            self.assertNotIn(owner, {"controlador_app", "controlador_worker"}, table)

        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                SELECT tablename, qual, with_check
                FROM pg_policies
                WHERE schemaname=%s AND tablename = ANY(%s)
                """,
                (self.schema, list(protected)),
            )
            policies = cursor.fetchall()
        self.assertEqual({row[0] for row in policies}, set(protected))
        for table, qual, with_check in policies:
            self.assertIn("current_tenant_id", qual, table)
            self.assertIn("current_subject_id", qual, table)
            self.assertIn("current_tenant_id", with_check, table)
            self.assertIn("current_subject_id", with_check, table)

        with self.admin.cursor() as cursor:
            cursor.execute(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname IN (%s,%s)",
                (self.app_login, self.worker_login),
            )
            self.assertEqual(cursor.fetchall(), [(False, False), (False, False)])

    def test_restricted_app_enforces_tenant_and_subject_for_reads_and_writes(self):
        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
                VALUES
                    ('tenant-a','subject-a','private','{"secret":"A"}'::jsonb),
                    ('tenant-a','subject-b','private','{"secret":"B"}'::jsonb),
                    ('tenant-b','subject-a','private','{"secret":"C"}'::jsonb)
                """
            )

        app = self._connect_as(self.app_login, self.app_password)
        try:
            own = self._scope(
                app,
                self._assertion("tenant-a", "subject-a"),
                "SELECT tenant_id, subject_id FROM controlador_tenant_state WHERE key='private'",
            )
            self.assertEqual(own, [("tenant-a", "subject-a")])

            # Cross-subject and cross-tenant writes must not modify hidden rows.
            with app.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE controlador_tenant_state
                    SET value_json='{"secret":"overwritten"}'::jsonb
                    WHERE tenant_id='tenant-a' AND subject_id='subject-b' AND key='private'
                    """
                )
                self.assertEqual(cursor.rowcount, 0)
                cursor.execute(
                    "DELETE FROM controlador_tenant_state "
                    "WHERE tenant_id='tenant-b' AND subject_id='subject-a' AND key='private'"
                )
                self.assertEqual(cursor.rowcount, 0)

            # The old freely mutable tenant GUC is irrelevant to the policy.
            with app.cursor() as cursor:
                cursor.execute("SELECT set_config('app.tenant_id','tenant-b',TRUE)")
                cursor.execute(
                    "SELECT tenant_id, subject_id FROM controlador_tenant_state WHERE key='private'"
                )
                self.assertEqual(cursor.fetchall(), [("tenant-a", "subject-a")])

            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self._scope(
                    app,
                    self._assertion("tenant-a", "subject-a"),
                    """
                    INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
                    VALUES ('tenant-b','subject-a','forged','{"secret":"bad"}'::jsonb)
                    """,
                )
            app.rollback()

            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self._scope(
                    app,
                    self._assertion("tenant-a", "subject-a"),
                    """
                    INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
                    VALUES ('tenant-a','subject-b','forged-subject','{"secret":"bad"}'::jsonb)
                    """,
                )
            app.rollback()

            # Same tenant, different subject is not visible and cannot be changed.
            other_subject = self._scope(
                app,
                self._assertion("tenant-a", "subject-b"),
                "SELECT tenant_id, subject_id FROM controlador_tenant_state WHERE key='private'",
            )
            self.assertEqual(other_subject, [("tenant-a", "subject-b")])
            with app.cursor() as cursor:
                cursor.execute(
                    "SELECT security.current_tenant_id(), security.current_subject_id()"
                )
                self.assertEqual(cursor.fetchone(), ("tenant-a", "subject-b"))
        finally:
            app.close()

        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                SELECT tenant_id, subject_id, value_json->>'secret'
                FROM controlador_tenant_state WHERE key='private'
                ORDER BY tenant_id, subject_id
                """
            )
            self.assertEqual(
                cursor.fetchall(),
                [
                    ("tenant-a", "subject-a", "A"),
                    ("tenant-a", "subject-b", "B"),
                    ("tenant-b", "subject-a", "C"),
                ],
            )

    def test_assistant_fiscal_and_worker_lease_ownership_are_database_enforced(self):
        tenant, subject = "tenant-assistant", "subject-owner"
        context_key = f"tenant:{tenant}:subject:{subject}"
        assistant_owner = hashlib.sha256(context_key.encode("utf-8")).hexdigest()
        fiscal_owner = "tenant:" + hashlib.sha256(
            b"controlador-trading:tenant-fiscal-owner:v1:" + context_key.encode("utf-8")
        ).hexdigest()

        app = self._connect_as(self.app_login, self.app_password)
        try:
            assertion = self._assertion(tenant, subject)
            with app.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (assertion,),
                )
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_conversations(id, owner, title)
                    VALUES ('conversation-a', %s, 'Privada')
                    """,
                    (assistant_owner,),
                )
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_messages(conversation_id, role, content)
                    VALUES ('conversation-a','user','Mensagem privada')
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO controlador_fiscal_reserve_settings(owner_id, category, rate)
                    VALUES (%s, 'general', 10)
                    """,
                    (fiscal_owner,),
                )
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_connection_timeframe_processing_lease
                        (lease_key, owner_token, expires_at)
                    VALUES ('lease-a', 'token-a', 9999999999)
                    """
                )
                cursor.execute(
                    "SELECT id FROM controlador_assistant_conversations"
                )
                self.assertEqual(cursor.fetchall(), [("conversation-a",)])
                cursor.execute(
                    "SELECT content FROM controlador_assistant_messages"
                )
                self.assertEqual(cursor.fetchall(), [("Mensagem privada",)])
                cursor.execute(
                    "SELECT owner_id FROM controlador_fiscal_reserve_settings"
                )
                self.assertEqual(cursor.fetchall(), [(fiscal_owner,)])
                cursor.execute(
                    "SELECT lease_key FROM controlador_tenant_connection_timeframe_processing_lease"
                )
                self.assertEqual(cursor.fetchall(), [("lease-a",)])
            app.commit()

            # A different user in the same tenant gets no assistant, fiscal or lease rows.
            with app.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (self._assertion(tenant, "subject-other"),),
                )
                cursor.execute("SELECT id FROM controlador_assistant_conversations")
                self.assertEqual(cursor.fetchall(), [])
                cursor.execute("SELECT owner_id FROM controlador_fiscal_reserve_settings")
                self.assertEqual(cursor.fetchall(), [])
                cursor.execute(
                    "SELECT lease_key FROM controlador_tenant_connection_timeframe_processing_lease"
                )
                self.assertEqual(cursor.fetchall(), [])

                # A subject cannot forge the opaque owner key of another subject.
                with self.assertRaises(psycopg.errors.RaiseException):
                    cursor.execute(
                        """
                        INSERT INTO controlador_assistant_conversations(id, owner, title)
                        VALUES ('conversation-forged', %s, 'Não autorizada')
                        """,
                        (assistant_owner,),
                    )
            app.rollback()

            with app.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (self._assertion(tenant, "subject-other"),),
                )
                with self.assertRaises(psycopg.errors.RaiseException):
                    cursor.execute(
                        """
                        INSERT INTO controlador_fiscal_reserve_settings(owner_id, category, rate)
                        VALUES (%s, 'general', 12)
                        """,
                        (fiscal_owner,),
                    )
            app.rollback()
        finally:
            app.close()

    def test_missing_forged_and_expired_assertions_fail_closed_and_secrets_are_hidden(self):
        app = self._connect_as(self.app_login, self.app_password)
        try:
            with app.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM controlador_tenant_state")
                self.assertEqual(cursor.fetchone(), (0,))
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    ("not-a-valid-signed-assertion",),
                )
                cursor.execute("SELECT count(*) FROM controlador_tenant_state")
                self.assertEqual(cursor.fetchone(), (0,))
            app.rollback()

            expired = self._assertion("tenant-a", "subject-a", now=1)
            with app.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (expired,),
                )
                cursor.execute("SELECT count(*) FROM controlador_tenant_state")
                self.assertEqual(cursor.fetchone(), (0,))
            app.rollback()

            now = int(time.time())
            valid_shape = {
                "aud": "controlador-postgres-rls",
                "exp": now + 60,
                "iat": now,
                "iss": "https://identity.example",
                "kid": self.key_id,
                "sub": "subject-a",
                "tenant_id": "tenant-a",
            }
            for missing in ("exp", "iat", "sub", "tenant_id"):
                malformed_claims = dict(valid_shape)
                malformed_claims.pop(missing)
                with app.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                        (self._signed_claims(malformed_claims),),
                    )
                    cursor.execute("SELECT security.current_verified_claims()")
                    self.assertEqual(cursor.fetchone(), (None,))
                app.rollback()

            wrong_audience = dict(valid_shape, aud="wrong-audience")
            with app.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (self._signed_claims(wrong_audience),),
                )
                cursor.execute("SELECT security.current_verified_claims()")
                self.assertEqual(cursor.fetchone(), (None,))
            app.rollback()

            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                with app.cursor() as cursor:
                    cursor.execute("SELECT secret FROM security.rls_signing_keys")
            app.rollback()
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                with app.cursor() as cursor:
                    cursor.execute("SELECT * FROM controlador_tenant_memberships")
            app.rollback()
        finally:
            app.close()

    def test_scoped_connection_factory_validates_real_app_and_worker_logins(self):
        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
                VALUES ('tenant-factory','subject-app','scoped','{"ok":true}'::jsonb)
                """
            )
            cursor.execute(
                """
                INSERT INTO controlador_tenant_connection_timeframe_watch
                    (tenant_id, subject_id, connection_id, symbol, timeframe, enabled, created_at)
                VALUES ('tenant-factory','subject-app','connection-factory','EURUSD','M5',1,1.0)
                """
            )

        class LoginFactory:
            shared_database = True
            production_durable = False

            def __init__(inner_self, role, password):
                inner_self.role = role
                inner_self.password = password

            def __call__(inner_self):
                return self._connect_as(inner_self.role, inner_self.password)

        app_factory = PostgresTenantAssertionConnectionFactory(
            LoginFactory(self.app_login, self.app_password)
        )
        with postgres_tenant_assertion_scope(
            self._assertion("tenant-factory", "subject-app")
        ):
            app_connection = app_factory()
            try:
                with app_connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT tenant_id, subject_id FROM controlador_tenant_state"
                    )
                    self.assertEqual(cursor.fetchall(), [("tenant-factory", "subject-app")])
            finally:
                app_connection.close()

        worker_factory = PostgresTenantAssertionConnectionFactory(
            LoginFactory(self.worker_login, self.worker_password),
            required_group="controlador_worker",
        )
        with postgres_tenant_task_scope(
            self.signer,
            TenantContext("tenant-factory", "subject-app"),
        ):
            worker_connection = worker_factory()
            try:
                with worker_connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT tenant_id, subject_id FROM controlador_tenant_connection_timeframe_watch"
                    )
                    self.assertEqual(cursor.fetchall(), [("tenant-factory", "subject-app")])
            finally:
                worker_connection.close()

        # A worker login cannot be used as an app login (or vice versa).
        wrong_group_factory = PostgresTenantAssertionConnectionFactory(
            LoginFactory(self.worker_login, self.worker_password),
            required_group="controlador_app",
        )
        with postgres_tenant_assertion_scope(
            self._assertion("tenant-factory", "subject-app")
        ):
            with self.assertRaises(RuntimeError):
                wrong_group_factory()

    def test_worker_requires_signed_task_identity_and_cannot_cross_subjects(self):
        with self.admin.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO controlador_tenant_connection_timeframe_watch
                    (tenant_id, subject_id, connection_id, symbol, timeframe, enabled, created_at)
                VALUES ('tenant-worker','subject-1','connection-1','EURUSD','M5',1,1.0)
                """
            )
        worker = self._connect_as(self.worker_login, self.worker_password)
        try:
            with worker.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM controlador_tenant_connection_timeframe_watch")
                self.assertEqual(cursor.fetchone(), (0,))
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (self._assertion("tenant-worker", "subject-1"),),
                )
                cursor.execute(
                    "SELECT tenant_id, subject_id FROM controlador_tenant_connection_timeframe_watch"
                )
                self.assertEqual(cursor.fetchall(), [("tenant-worker", "subject-1")])
                cursor.execute(
                    "SELECT set_config('app.tenant_assertion', %s, TRUE)",
                    (self._assertion("tenant-worker", "subject-2"),),
                )
                cursor.execute("SELECT count(*) FROM controlador_tenant_connection_timeframe_watch")
                self.assertEqual(cursor.fetchone(), (0,))
        finally:
            worker.close()


if __name__ == "__main__":
    unittest.main()
