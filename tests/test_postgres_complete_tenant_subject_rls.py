from __future__ import annotations

import os
import time

import psycopg
import pytest

from security.postgres_tenant_assertion import PostgresTenantAssertionSigner


OWNER_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "")
APP_DSN = os.getenv("CONTROLADOR_TEST_APP_DSN", "")
IDENTITY_DSN = os.getenv("CONTROLADOR_TEST_IDENTITY_DSN", "")
WORKER_DSN = os.getenv("CONTROLADOR_TEST_WORKER_DSN", "")
SECRET_HEX = os.getenv("CONTROLADOR_TEST_RLS_SECRET_HEX", "")
ISSUER = "https://issuer.test/controlador"
KEY_ID = "ci-rls-key"

pytestmark = pytest.mark.skipif(
    not all((OWNER_DSN, APP_DSN, IDENTITY_DSN, WORKER_DSN, SECRET_HEX)),
    reason="PostgreSQL 16 restricted-role integration DSNs are not configured",
)


@pytest.fixture(scope="module")
def signer():
    return PostgresTenantAssertionSigner(
        key_id=KEY_ID,
        secret=bytes.fromhex(SECRET_HEX),
        audience="controlador-postgres-rls",
        issuer=ISSUER,
        ttl_seconds=60,
    )


def issue(signer, tenant, subject, *, now=None):
    return signer.issue(tenant_id=tenant, subject_id=subject, now=now)


def scoped_app(signer, tenant="tenant-a", subject="subject-1"):
    connection = psycopg.connect(APP_DSN)
    token = issue(signer, tenant, subject)
    connection.execute("SELECT set_config('app.tenant_assertion', %s, true)", (token,))
    return connection


def test_restricted_roles_and_verified_tenant_subject_rls(signer):
    with psycopg.connect(OWNER_DSN) as owner:
        # CI-only key and representative records for three distinct principals.
        owner.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (key_id) DO UPDATE
            SET secret=EXCLUDED.secret, issuer=EXCLUDED.issuer, active=TRUE
            """,
            (KEY_ID, bytes.fromhex(SECRET_HEX), ISSUER),
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_directory(issuer, tenant_id, status)
            VALUES (%s, 'tenant-a', 'ACTIVE')
            ON CONFLICT (issuer, tenant_id) DO UPDATE SET status='ACTIVE'
            """,
            (ISSUER,),
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_memberships(issuer, tenant_id, subject_id, status)
            VALUES (%s, 'tenant-a', 'subject-1', 'ACTIVE'),
                   (%s, 'tenant-a', 'subject-2', 'ACTIVE')
            ON CONFLICT (issuer, tenant_id, subject_id)
            DO UPDATE SET status='ACTIVE'
            """,
            (ISSUER, ISSUER),
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
            VALUES ('tenant-a','subject-1','rls-proof','{"owner":"a1"}'),
                   ('tenant-a','subject-2','rls-proof','{"owner":"a2"}'),
                   ('tenant-b','subject-1','rls-proof','{"owner":"b1"}')
            ON CONFLICT (tenant_id, subject_id, key)
            DO UPDATE SET value_json=EXCLUDED.value_json
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_assistant_conversations
                (id, owner, title, tenant_id, subject_id)
            VALUES
                ('rls-conversation-a1','legacy-a1','A1','tenant-a','subject-1'),
                ('rls-conversation-a2','legacy-a2','A2','tenant-a','subject-2')
            ON CONFLICT (id) DO UPDATE
            SET tenant_id=EXCLUDED.tenant_id, subject_id=EXCLUDED.subject_id
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_assistant_messages
                (conversation_id, role, content, tenant_id, subject_id)
            VALUES
                ('rls-conversation-a1','user','private-a1','tenant-a','subject-1'),
                ('rls-conversation-a2','user','private-a2','tenant-a','subject-2')
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_connection_timeframe_watch
                (tenant_id, subject_id, connection_id, symbol, timeframe, enabled, created_at)
            VALUES
                ('tenant-a','subject-1','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','EURUSD','5m',1,1),
                ('tenant-a','subject-2','bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb','GBPUSD','1m',1,1)
            ON CONFLICT (tenant_id, subject_id, connection_id, symbol, timeframe)
            DO UPDATE SET enabled=1
            """
        )

    # The application login is a restricted non-owner, non-superuser, non-BYPASSRLS role.
    with psycopg.connect(APP_DSN) as app:
        attrs = app.execute(
            """
            SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb
            FROM pg_roles WHERE rolname=current_user
            """
        ).fetchone()
        assert attrs == (False, False, False, False)

        # No signed identity means no rows, even if the legacy freely mutable GUC is set.
        app.execute("SELECT set_config('app.tenant_id','tenant-a',true)")
        assert app.execute(
            "SELECT count(*) FROM controlador_tenant_state WHERE key='rls-proof'"
        ).fetchone()[0] == 0

        # Valid signature reveals only the exact tenant + subject rows.
        app.execute(
            "SELECT set_config('app.tenant_assertion', %s, true)",
            (issue(signer, "tenant-a", "subject-1"),),
        )
        assert app.execute("SELECT security.current_tenant_id(), security.current_subject_id()").fetchone() == (
            "tenant-a", "subject-1"
        )
        rows = app.execute(
            "SELECT tenant_id, subject_id FROM controlador_tenant_state WHERE key='rls-proof'"
        ).fetchall()
        assert rows == [("tenant-a", "subject-1")]

        # A caller cannot switch tenant or subject by changing the old GUC.
        app.execute("SELECT set_config('app.tenant_id','tenant-b',true)")
        assert app.execute(
            "SELECT count(*) FROM controlador_tenant_state WHERE key='rls-proof'"
        ).fetchone()[0] == 1

        # Cross-subject write is rejected by WITH CHECK, not merely hidden on read.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute(
                """
                INSERT INTO controlador_tenant_state(tenant_id,subject_id,key,value_json)
                VALUES ('tenant-a','subject-2','cross-write','{}')
                """
            )
        app.rollback()

        # A forged assertion and an expired, correctly signed assertion fail closed.
        app.execute(
            "SELECT set_config('app.tenant_assertion', 'not-a-valid-signed-assertion', true)"
        )
        assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0
        app.execute(
            "SELECT set_config('app.tenant_assertion', %s, true)",
            (issue(signer, "tenant-a", "subject-1", now=1),),
        )
        assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0

    # Same tenant, different subject: assistant parent and child rows remain private.
    with scoped_app(signer, "tenant-a", "subject-1") as app:
        assert app.execute(
            "SELECT content FROM controlador_assistant_messages WHERE conversation_id='rls-conversation-a1'"
        ).fetchall() == [("private-a1",)]
        assert app.execute(
            "SELECT count(*) FROM controlador_assistant_messages WHERE conversation_id='rls-conversation-a2'"
        ).fetchone()[0] == 0

    with scoped_app(signer, "tenant-a", "subject-2") as app:
        assert app.execute(
            "SELECT count(*) FROM controlador_assistant_conversations WHERE id='rls-conversation-a1'"
        ).fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute(
                """
                INSERT INTO controlador_assistant_messages
                    (conversation_id, role, content, tenant_id, subject_id)
                VALUES ('rls-conversation-a1','user','cross-parent','tenant-a','subject-2')
                """
            )
        app.rollback()

    # Fiscal owner binding is computed from signed claims; a different subject
    # in the same tenant cannot see or attach to that owner.
    with scoped_app(signer, "tenant-a", "subject-1") as app:
        owner_id = app.execute("SELECT security.ensure_fiscal_owner_binding()").fetchone()[0]
        assert owner_id.startswith("tenant:")
        app.execute(
            """
            INSERT INTO controlador_fiscal_reserve_settings(owner_id,category,rate)
            VALUES (%s,'BR_DAY_TRADE',20)
            """,
            (owner_id,),
        )
        app.commit()
    with scoped_app(signer, "tenant-a", "subject-2") as app:
        assert app.execute(
            "SELECT count(*) FROM controlador_fiscal_reserve_settings WHERE owner_id=%s",
            (owner_id,),
        ).fetchone()[0] == 0

    # Lease table is not directly accessible. Scoped SECURITY DEFINER operations
    # namespace the same raw key by verified tenant + subject.
    with scoped_app(signer, "tenant-a", "subject-1") as app:
        assert app.execute(
            "SELECT security.acquire_tenant_lease(%s,%s,%s,%s)",
            ("controlador_tenant_connection_timeframe_processing_lease","same-key","token-a1",60),
        ).fetchone()[0] is True
        assert app.execute(
            "SELECT security.owns_tenant_lease(%s,%s,%s)",
            ("controlador_tenant_connection_timeframe_processing_lease","same-key","token-a1"),
        ).fetchone()[0] is True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("SELECT * FROM controlador_tenant_connection_timeframe_processing_lease")
        app.rollback()
    with scoped_app(signer, "tenant-a", "subject-2") as app:
        assert app.execute(
            "SELECT security.owns_tenant_lease(%s,%s,%s)",
            ("controlador_tenant_connection_timeframe_processing_lease","same-key","token-a1"),
        ).fetchone()[0] is False

    # The worker login has no BYPASSRLS or table access; its only cross-tenant
    # scheduler capability is the narrow SECURITY DEFINER function.
    with psycopg.connect(WORKER_DSN) as worker:
        attrs = worker.execute(
            """
            SELECT r.rolsuper, r.rolbypassrls, r.rolcanlogin
            FROM pg_roles r WHERE r.rolname='controlador_worker'
            """
        ).fetchone()
        assert attrs == (False, False, False)
        watches = worker.execute(
            "SELECT tenant_id, subject_id, symbol FROM security.list_active_timeframe_watches('account') ORDER BY tenant_id, subject_id"
        ).fetchall()
        assert watches == [
            ("tenant-a", "subject-1", "EURUSD"),
            ("tenant-a", "subject-2", "GBPUSD"),
        ]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            worker.execute("SELECT * FROM controlador_tenant_connection_timeframe_watch")

    # Identity login can ask only the membership decision function, not enumerate
    # directory/membership rows or read tenant data.
    with psycopg.connect(IDENTITY_DSN) as identity:
        assert identity.execute(
            "SELECT security.is_active_membership(%s,%s,%s)",
            (ISSUER, "tenant-a", "subject-1"),
        ).fetchone()[0] is True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            identity.execute("SELECT * FROM controlador_tenant_memberships")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            identity.execute("SELECT * FROM controlador_tenant_state")

    # The application cannot read key material, membership control-plane data,
    # fiscal owner bindings, or lease rows directly.
    with scoped_app(signer) as app:
        for sql in (
            "SELECT * FROM security.rls_signing_keys",
            "SELECT * FROM controlador_tenant_memberships",
            "SELECT * FROM controlador_fiscal_owner_bindings",
            "SELECT * FROM controlador_tenant_connection_timeframe_processing_lease",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(sql)
            app.rollback()

    # All direct tenant+subject tables must be FORCE RLS with a subject-aware policy.
    expected_tables = {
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
    }
    with psycopg.connect(OWNER_DSN) as owner:
        rows = owner.execute(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                   EXISTS (
                       SELECT 1 FROM pg_policies p
                       WHERE p.schemaname='public' AND p.tablename=c.relname
                         AND p.policyname='tenant_subject_isolation'
                         AND p.qual LIKE '%current_subject_id%'
                         AND p.with_check LIKE '%current_subject_id%'
                   )
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname = ANY(%s)
            """,
            (list(expected_tables),),
        ).fetchall()
    assert {row[0] for row in rows} == expected_tables
    assert all(row[1:] == (True, True, True) for row in rows)
