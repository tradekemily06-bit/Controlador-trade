from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

import pytest

psycopg = pytest.importorskip("psycopg")

from security.postgres_tenant_assertion import (
    PostgresTenantAssertionSigner,
    set_postgres_tenant_assertion,
)
from security.postgres_tenant_storage import PostgresTenantStorage


class _MigrationFactory:
    shared_database = True
    production_durable = True

    def __call__(self):
        return psycopg.connect(os.environ["CONTROLADOR_RLS_OWNER_DSN"])


@pytest.fixture(scope="module", autouse=True)
def migrated_postgres_16():
    owner_dsn = os.getenv("CONTROLADOR_RLS_OWNER_DSN")
    app_dsn = os.getenv("CONTROLADOR_RLS_APP_DSN")
    worker_dsn = os.getenv("CONTROLADOR_RLS_WORKER_DSN")
    identity_dsn = os.getenv("CONTROLADOR_RLS_IDENTITY_DSN")
    secret_hex = os.getenv("CONTROLADOR_RLS_SECRET_HEX")
    if not owner_dsn or not app_dsn or not worker_dsn or not identity_dsn or not secret_hex:
        pytest.skip("requires isolated PostgreSQL 16 owner/app DSNs and CI signing key")

    with psycopg.connect(owner_dsn) as owner:
        owner.execute(
            """
            DO $setup$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='controlador_app') THEN
                    CREATE ROLE controlador_app NOLOGIN NOSUPERUSER NOBYPASSRLS;
                END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='rls_app') THEN
                    CREATE ROLE rls_app LOGIN PASSWORD 'ci-only-password'
                        NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT NOBYPASSRLS;
                END IF;
            END
            $setup$
            """
        )
        owner.execute("GRANT controlador_app TO rls_app")
        owner.execute(
            """
            DO $identity_login$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='rls_identity') THEN
                    CREATE ROLE rls_identity LOGIN INHERIT PASSWORD 'ci-identity-password'
                        NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
                END IF;
            END
            $identity_login$
            """
        )
        owner.execute(
            """
            DO $worker$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='rls_worker') THEN
                    CREATE ROLE rls_worker LOGIN INHERIT PASSWORD 'ci-worker-password'
                        NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
                END IF;
            END
            $worker$
            """
        )
        owner.commit()

    PostgresTenantStorage(_MigrationFactory()).initialize_schema()
    with psycopg.connect(owner_dsn) as owner:
        owner.execute("GRANT controlador_tenant_worker TO rls_worker")
        owner.execute("GRANT controlador_identity_reader TO rls_identity")
        owner.commit()

    secret = bytes.fromhex(secret_hex)
    with psycopg.connect(owner_dsn) as owner:
        owner.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id,secret,issuer,active)
            VALUES ('ci-subject-key',%s,'https://identity.example',TRUE)
            ON CONFLICT (key_id) DO UPDATE
            SET secret=EXCLUDED.secret,issuer=EXCLUDED.issuer,active=TRUE
            """,
            (secret,),
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_directory(issuer,tenant_id,status)
            VALUES ('https://identity.example','tenant-a','ACTIVE')
            ON CONFLICT (issuer,tenant_id) DO UPDATE SET status=EXCLUDED.status
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_memberships(issuer,tenant_id,subject_id,status,roles_json)
            VALUES ('https://identity.example','tenant-a','user-a','ACTIVE','["member"]'::jsonb)
            ON CONFLICT (issuer,tenant_id,subject_id) DO UPDATE SET status=EXCLUDED.status
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_state(tenant_id,subject_id,key,value_json)
            VALUES
              ('tenant-a','user-a','rls-a','{"owner":"a"}'::jsonb),
              ('tenant-a','user-b','rls-b','{"owner":"b"}'::jsonb),
              ('tenant-b','user-c','rls-c','{"owner":"c"}'::jsonb)
            ON CONFLICT (tenant_id,subject_id,key) DO UPDATE
            SET value_json=EXCLUDED.value_json
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_assistant_conversations(id,owner,title,tenant_id,subject_id)
            VALUES
              ('rls-conv-a','legacy-a','A','tenant-a','user-a'),
              ('rls-conv-b','legacy-b','B','tenant-a','user-b')
            ON CONFLICT (id) DO UPDATE
            SET tenant_id=EXCLUDED.tenant_id,subject_id=EXCLUDED.subject_id
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_assistant_messages(conversation_id,role,content,tenant_id,subject_id)
            VALUES
              ('rls-conv-a','user','private A','tenant-a','user-a'),
              ('rls-conv-b','user','private B','tenant-a','user-b')
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_fiscal_owner_bindings(tenant_id,subject_id,owner_id)
            VALUES ('tenant-a','user-a','fiscal-owner-a'),('tenant-a','user-b','fiscal-owner-b')
            ON CONFLICT (tenant_id,subject_id) DO UPDATE SET owner_id=EXCLUDED.owner_id
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_fiscal_reserve_settings(owner_id,category,rate)
            VALUES ('fiscal-owner-a','stocks',15),('fiscal-owner-b','stocks',20)
            ON CONFLICT (owner_id,category) DO UPDATE SET rate=EXCLUDED.rate
            """
        )
        audit_count = owner.execute(
            "SELECT count(*) FROM controlador_fiscal_owner_binding_audit WHERE tenant_id='tenant-a'"
        ).fetchone()[0]
        assert audit_count == 2
        owner.execute(
            """
            INSERT INTO controlador_tenant_connection_timeframe_processing_lease
                (lease_key,owner_token,expires_at,tenant_id,subject_id)
            VALUES ('rls-lease-a','token-a',9999999999,'tenant-a','user-a'),
                   ('rls-lease-b','token-b',9999999999,'tenant-a','user-b')
            ON CONFLICT (lease_key) DO UPDATE
            SET tenant_id=EXCLUDED.tenant_id,subject_id=EXCLUDED.subject_id
            """
        )
        owner.commit()
    yield
    with psycopg.connect(owner_dsn) as owner:
        owner.execute("DELETE FROM controlador_tenant_memberships WHERE issuer='https://identity.example' AND tenant_id='tenant-a'")
        owner.execute("DELETE FROM controlador_tenant_directory WHERE issuer='https://identity.example' AND tenant_id='tenant-a'")
        owner.execute("DELETE FROM controlador_tenant_state WHERE key LIKE 'rls-%'")
        owner.execute("DELETE FROM controlador_assistant_messages WHERE conversation_id LIKE 'rls-conv-%'")
        owner.execute("DELETE FROM controlador_assistant_conversations WHERE id LIKE 'rls-conv-%'")
        owner.execute("DELETE FROM controlador_fiscal_reserve_settings WHERE owner_id LIKE 'fiscal-owner-%'")
        owner.execute("DELETE FROM controlador_fiscal_owner_bindings WHERE owner_id LIKE 'fiscal-owner-%'")
        owner.execute("DELETE FROM controlador_tenant_connection_timeframe_processing_lease WHERE lease_key LIKE 'rls-lease-%'")
        owner.execute("DELETE FROM security.rls_signing_keys WHERE key_id='ci-subject-key'")
        owner.commit()


def _signer():
    return PostgresTenantAssertionSigner(
        key_id="ci-subject-key",
        secret=bytes.fromhex(os.environ["CONTROLADOR_RLS_SECRET_HEX"]),
        audience="controlador-postgres-rls",
        issuer="https://identity.example",
        ttl_seconds=60,
    )


def _scoped_app(tenant="tenant-a", subject="user-a", *, now=None):
    connection = psycopg.connect(os.environ["CONTROLADOR_RLS_APP_DSN"])
    cursor = connection.cursor()
    assertion = _signer().issue(tenant_id=tenant, subject_id=subject, now=now)
    set_postgres_tenant_assertion(cursor, assertion)
    return connection, cursor


def test_postgresql_16_forces_rls_for_every_tenant_owned_table(migrated_postgres_16):
    expected = [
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
        "controlador_tenant_connection_timeframe_processing_lease",
        "controlador_market_timeframe_processing_lease",
        "controlador_assistant_conversations",
        "controlador_assistant_messages",
        "controlador_fiscal_reserve_settings",
        "controlador_fiscal_reserve_entries",
        "controlador_fiscal_reserve_pending_foreign",
        "controlador_fiscal_pending_reviews",
        "controlador_fiscal_reserve_pending_domestic",
        "controlador_fiscal_domestic_pending_reviews",
    ]
    with psycopg.connect(os.environ["CONTROLADOR_RLS_OWNER_DSN"]) as owner:
        rows = owner.execute(
            """
            SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname = ANY(%s)
            """,
            (expected,),
        ).fetchall()
        found = {row[0]: (row[1], row[2]) for row in rows}
        assert set(found) == set(expected)
        assert all(enabled and forced for enabled, forced in found.values())
        role = owner.execute(
            "SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname='rls_app'"
        ).fetchone()
        assert role == (False, False)
        role_grants = owner.execute(
            """
            SELECT
              has_table_privilege('controlador_identity_reader','controlador_tenant_memberships','SELECT'),
              has_table_privilege('controlador_membership_admin','controlador_tenant_memberships','INSERT'),
              has_table_privilege('controlador_audit_reader','controlador_tenant_membership_audit','SELECT'),
              has_table_privilege('controlador_fiscal_owner_admin','controlador_fiscal_owner_bindings','INSERT'),
              has_table_privilege('controlador_calendar_ingester','controlador_economic_calendar_observations','INSERT'),
              has_table_privilege('controlador_app','controlador_tenant_memberships','SELECT'),
              has_table_privilege('controlador_app','controlador_fiscal_owner_bindings','SELECT'),
              has_table_privilege('controlador_app','controlador_economic_calendar_observations','INSERT')
            """
        ).fetchone()
        assert role_grants == (True,True,True,True,True,False,False,False)
        owned = owner.execute(
            """
            SELECT c.relname FROM pg_class c
            JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_roles r ON r.oid=c.relowner
            WHERE n.nspname='public' AND r.rolname IN ('rls_app','controlador_app')
              AND c.relname = ANY(%s)
            """,
            (expected,),
        ).fetchall()
        assert owned == []


def test_restricted_role_cannot_read_or_mutate_other_subject_or_tenant(migrated_postgres_16):
    connection, cursor = _scoped_app()
    try:
        assert cursor.execute(
            "SELECT key FROM controlador_tenant_state ORDER BY key"
        ).fetchall() == [("rls-a",)]
        assert cursor.execute(
            "UPDATE controlador_tenant_state SET value_json='{}'::jsonb WHERE key='rls-b'"
        ).rowcount == 0
        assert cursor.execute(
            "UPDATE controlador_tenant_state SET value_json='{}'::jsonb WHERE key='rls-c'"
        ).rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cursor.execute(
                """
                INSERT INTO controlador_tenant_state(tenant_id,subject_id,key,value_json)
                VALUES ('tenant-a','user-b','rls-forged','{}'::jsonb)
                """
            )
        connection.rollback()
    finally:
        connection.close()


def test_assistant_and_fiscal_records_are_owned_by_verified_subject(migrated_postgres_16):
    connection, cursor = _scoped_app()
    try:
        assert cursor.execute(
            "SELECT id FROM controlador_assistant_conversations ORDER BY id"
        ).fetchall() == [("rls-conv-a",)]
        assert cursor.execute(
            "SELECT content FROM controlador_assistant_messages"
        ).fetchall() == [("private A",)]
        assert cursor.execute(
            "SELECT owner_id,category FROM controlador_fiscal_reserve_settings"
        ).fetchall() == [("fiscal-owner-a","stocks")]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cursor.execute("SELECT lease_key FROM controlador_tenant_connection_timeframe_processing_lease")
        connection.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cursor.execute("SELECT owner_id FROM controlador_fiscal_owner_bindings")
        connection.rollback()
    finally:
        connection.close()



def test_identity_reader_login_can_only_read_control_plane_membership(migrated_postgres_16):
    with psycopg.connect(os.environ["CONTROLADOR_RLS_IDENTITY_DSN"]) as identity:
        row = identity.execute(
            """
            SELECT tenant_id,subject_id,status
            FROM controlador_tenant_memberships
            WHERE issuer='https://identity.example' AND tenant_id='tenant-a'
            """
        ).fetchall()
        assert row == [("tenant-a","user-a","ACTIVE")]
        identity.commit()
        with identity.transaction():
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                identity.execute(
                    "UPDATE controlador_tenant_memberships SET status='REVOKED' "
                    "WHERE issuer='https://identity.example' AND tenant_id='tenant-a' "
                    "AND subject_id='user-a'"
                )
        with identity.transaction():
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                identity.execute("SELECT key FROM controlador_tenant_state")
        with identity.transaction():
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                identity.execute("SELECT secret FROM security.rls_signing_keys")


def test_worker_role_has_only_assertion_scoped_lease_access(migrated_postgres_16):
    connection = psycopg.connect(os.environ["CONTROLADOR_RLS_WORKER_DSN"])
    try:
        cursor = connection.cursor()
        set_postgres_tenant_assertion(
            cursor, _signer().issue(tenant_id="tenant-a", subject_id="user-a")
        )
        assert cursor.execute(
            "SELECT lease_key FROM controlador_tenant_connection_timeframe_processing_lease"
        ).fetchall() == [("rls-lease-a",)]
        assert cursor.execute(
            "UPDATE controlador_tenant_connection_timeframe_processing_lease "
            "SET owner_token='stolen' WHERE lease_key='rls-lease-b'"
        ).rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cursor.execute("SELECT key FROM controlador_tenant_state")
        connection.rollback()
    finally:
        connection.close()


def test_forged_expired_missing_or_spoofed_assertion_fails_closed(migrated_postgres_16):
    app_dsn = os.environ["CONTROLADOR_RLS_APP_DSN"]
    signer = _signer()
    with psycopg.connect(app_dsn) as app:
        with app.transaction():
            app.execute("SELECT set_config('app.tenant_id','tenant-b',true)")
            assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0

        with app.transaction():
            assertion = signer.issue(tenant_id="tenant-a",subject_id="user-a")
            set_postgres_tenant_assertion(app.cursor(),assertion)
            app.execute("SELECT set_config('app.tenant_id','tenant-b',true)")
            assert app.execute(
                "SELECT key FROM controlador_tenant_state ORDER BY key"
            ).fetchall() == [("rls-a",)]

        with app.transaction():
            expired = signer.issue(
                tenant_id="tenant-a",subject_id="user-a",now=int(time.time())-120
            )
            set_postgres_tenant_assertion(app.cursor(),expired)
            assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0

        with app.transaction():
            assertion = signer.issue(tenant_id="tenant-a",subject_id="user-a")
            forged = assertion.rsplit(".",1)[0] + "." + ("0"*64)
            set_postgres_tenant_assertion(app.cursor(),forged)
            assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0

        with app.transaction():
            assertion = signer.issue(tenant_id="tenant-a",subject_id="user-a")
            payload_part = assertion.split(".",1)[0]
            claims = json.loads(base64.urlsafe_b64decode(
                payload_part + "=" * ((4-len(payload_part)%4)%4)
            ))
            claims.pop("aud",None)
            payload = base64.urlsafe_b64encode(
                json.dumps(claims,sort_keys=True,separators=(",",":")).encode()
            ).rstrip(b"=").decode("ascii")
            signature = hmac.new(
                bytes.fromhex(os.environ["CONTROLADOR_RLS_SECRET_HEX"]),
                payload.encode("ascii"),hashlib.sha256
            ).hexdigest()
            set_postgres_tenant_assertion(app.cursor(),payload+"."+signature)
            assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0

        with app.transaction():
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("SELECT secret FROM security.rls_signing_keys")

        with app.transaction():
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("SELECT * FROM controlador_tenant_memberships")

        with app.transaction():
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("SELECT * FROM controlador_fiscal_owner_binding_audit")
