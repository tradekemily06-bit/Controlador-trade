from __future__ import annotations

import os
import time

import pytest

psycopg = pytest.importorskip("psycopg")

from security.postgres_tenant_assertion import (
    PostgresTenantAssertionSigner,
    set_postgres_tenant_assertion,
)
from security.postgres_tenant_storage import PostgresTenantStorage
from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    current_postgres_tenant_assertion,
    postgres_tenant_assertion_scope,
)


OWNER_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN")
APP_DSN = os.getenv("CONTROLADOR_TEST_APP_DSN")
IDENTITY_DSN = os.getenv("CONTROLADOR_TEST_IDENTITY_DSN")
SECRET_HEX = os.getenv("CONTROLADOR_TEST_RLS_SECRET_HEX")


class _AttestedTestFactory:
    """CI-only schema owner factory; never use this attestation in production."""

    shared_database = True
    production_durable = True

    def __call__(self):
        return psycopg.connect(OWNER_DSN)


pytestmark = pytest.mark.skipif(
    not OWNER_DSN or not APP_DSN or not IDENTITY_DSN or not SECRET_HEX,
    reason="requires isolated PostgreSQL owner/app DSNs and CI-only HMAC key",
)


DIRECT_TABLES = (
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
)

DENIED_LEASE_TABLES = (
    "controlador_tenant_connection_timeframe_processing_lease",
    "controlador_market_timeframe_processing_lease",
)

OTHER_PROTECTED_TABLES = (
    "controlador_assistant_conversations",
    "controlador_assistant_messages",
    "controlador_fiscal_reserve_settings",
    "controlador_fiscal_reserve_entries",
    "controlador_fiscal_reserve_pending_foreign",
    "controlador_fiscal_pending_reviews",
    "controlador_fiscal_reserve_pending_domestic",
    "controlador_fiscal_domestic_pending_reviews",
    "controlador_tenant_directory",
    "controlador_tenant_memberships",
    "controlador_tenant_membership_audit",
    "controlador_economic_calendar_observations",
)


def _signer() -> PostgresTenantAssertionSigner:
    return PostgresTenantAssertionSigner(
        key_id="ci-key",
        secret=bytes.fromhex(SECRET_HEX),
        audience="controlador-postgres-rls",
        issuer="https://identity.example",
        ttl_seconds=60,
    )


def _set_identity(connection, tenant: str, subject: str) -> None:
    set_postgres_tenant_assertion(
        connection.cursor(),
        _signer().issue(tenant_id=tenant, subject_id=subject),
    )


def _prepare_schema() -> None:
    PostgresTenantStorage(_AttestedTestFactory()).initialize_schema()
    with psycopg.connect(OWNER_DSN) as owner:
        secret = bytes.fromhex(SECRET_HEX)
        owner.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES ('ci-key', %s, 'https://identity.example', TRUE)
            ON CONFLICT (key_id) DO UPDATE
            SET secret=EXCLUDED.secret, issuer=EXCLUDED.issuer, active=TRUE
            """,
            (secret,),
        )
        owner.execute("DELETE FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%'")
        owner.execute(
            """
            INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
            VALUES
              ('tenant-a', 'user-a', 'rls-proof-a', '{"owner":"user-a"}'),
              ('tenant-a', 'user-b', 'rls-proof-b', '{"owner":"user-b"}'),
              ('tenant-b', 'user-c', 'rls-proof-c', '{"owner":"user-c"}')
            ON CONFLICT (tenant_id, subject_id, key)
            DO UPDATE SET value_json=EXCLUDED.value_json
            """
        )
        owner.execute(
            """
            INSERT INTO security.assistant_owner_bindings(owner, issuer, tenant_id, subject_id)
            VALUES
              ('assistant-owner-a', 'https://identity.example', 'tenant-a', 'user-a'),
              ('assistant-owner-b', 'https://identity.example', 'tenant-a', 'user-b')
            ON CONFLICT (owner) DO UPDATE
            SET issuer=EXCLUDED.issuer, tenant_id=EXCLUDED.tenant_id,
                subject_id=EXCLUDED.subject_id, status='ACTIVE'
            """
        )
        owner.execute(
            """
            INSERT INTO public.controlador_assistant_conversations(id, owner, title)
            VALUES
              ('rls-conversation-a', 'assistant-owner-a', 'A'),
              ('rls-conversation-b', 'assistant-owner-b', 'B')
            ON CONFLICT (id) DO UPDATE SET owner=EXCLUDED.owner, title=EXCLUDED.title
            """
        )
        owner.execute(
            "DELETE FROM public.controlador_assistant_messages WHERE conversation_id IN ('rls-conversation-a', 'rls-conversation-b')"
        )
        owner.execute(
            """
            INSERT INTO public.controlador_assistant_messages(conversation_id, role, content)
            SELECT id, 'user', 'private message'
            FROM public.controlador_assistant_conversations
            WHERE id IN ('rls-conversation-a', 'rls-conversation-b')
            """
        )
        owner.execute(
            """
            INSERT INTO security.fiscal_owner_bindings(owner_id, issuer, tenant_id, subject_id)
            VALUES
              ('fiscal-owner-a', 'https://identity.example', 'tenant-a', 'user-a'),
              ('fiscal-owner-b', 'https://identity.example', 'tenant-a', 'user-b')
            ON CONFLICT (owner_id) DO UPDATE
            SET issuer=EXCLUDED.issuer, tenant_id=EXCLUDED.tenant_id,
                subject_id=EXCLUDED.subject_id, status='ACTIVE'
            """
        )
        owner.execute(
            """
            INSERT INTO public.controlador_fiscal_reserve_entries
                (entry_id, owner_id, category, entry_type, realized_result_brl,
                 reserve_rate, reserve_amount_brl, reference, occurred_on,
                 created_at, notes)
            VALUES
              ('rls-fiscal-a', 'fiscal-owner-a', 'test', 'GAIN', 100, 10, 10,
               'rls-proof-a', '2026-12-01', '2026-12-01T00:00:00Z', ''),
              ('rls-fiscal-b', 'fiscal-owner-b', 'test', 'GAIN', 100, 10, 10,
               'rls-proof-b', '2026-12-01', '2026-12-01T00:00:00Z', '')
            ON CONFLICT (entry_id) DO NOTHING
            """
        )


def test_all_35_tables_have_an_explicit_security_classification():
    _prepare_schema()
    expected = set(DIRECT_TABLES + DENIED_LEASE_TABLES + OTHER_PROTECTED_TABLES)
    assert len(expected) == 35
    with psycopg.connect(OWNER_DSN) as owner:
        rows = owner.execute(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
            FROM pg_class c
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname = ANY(%s)
            """,
            (sorted(expected),),
        ).fetchall()
        actual = {name: (enabled, forced) for name, enabled, forced in rows}
        assert set(actual) == expected
        assert all(enabled and forced for enabled, forced in actual.values())

        policies = owner.execute(
            """
            SELECT tablename, policyname, qual, with_check
            FROM pg_policies
            WHERE schemaname='public'
            """
        ).fetchall()
        policy_by_table = {row[0]: row[1:] for row in policies}
        for table in DIRECT_TABLES:
            assert table in policy_by_table
            policy = " ".join(str(value or "") for value in policy_by_table[table])
            assert "current_tenant_id" in policy
            assert "current_subject_id" in policy
        for table in DENIED_LEASE_TABLES:
            assert table not in policy_by_table


def test_runtime_schema_verification_is_read_only_and_requires_restricted_role():
    _prepare_schema()

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    report = PostgresTenantStorage(AppFactory()).verify_schema()
    assert report["schema_verified"] is True
    assert report["table_count"] == 35
    assert report["forced_rls_table_count"] == 35
    assert report["lease_tables_blocked_pending_scoped_worker_api"] is True
    assert report["signing_keys_hidden_from_runtime_role"] is True

    # A superuser is not an acceptable runtime identity for this verifier.
    with pytest.raises(RuntimeError, match="PostgreSQL tenant RLS schema is incomplete or unsafe"):
        PostgresTenantStorage(_AttestedTestFactory()).verify_schema()


def test_restricted_application_role_is_tenant_and_subject_isolated():
    _prepare_schema()
    with psycopg.connect(APP_DSN) as app:
        role = app.execute(
            """
            SELECT r.rolsuper, r.rolbypassrls,
                   pg_has_role(current_user, 'postgres', 'MEMBER')
            FROM pg_roles r WHERE r.rolname=current_user
            """
        ).fetchone()
        assert role == (False, False, False)

        with app.transaction():
            assert app.execute(
                "SELECT count(*) FROM controlador_tenant_state"
            ).fetchone()[0] == 0

        with app.transaction():
            _set_identity(app, "tenant-a", "user-a")
            assert app.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%' ORDER BY key"
            ).fetchall() == [("rls-proof-a",)]
            # A same-tenant different subject is invisible.
            assert app.execute(
                "SELECT count(*) FROM controlador_tenant_state WHERE subject_id='user-b'"
            ).fetchone()[0] == 0
            # The legacy mutable tenant GUC cannot change the signed identity.
            app.execute("SELECT set_config('app.tenant_id', 'tenant-b', true)")
            assert app.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%'"
            ).fetchall() == [("rls-proof-a",)]
            assert app.execute(
                "UPDATE controlador_tenant_state SET value_json='{}'::jsonb "
                "WHERE tenant_id='tenant-a' AND subject_id='user-b' AND key='rls-proof-b'"
            ).rowcount == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with app.transaction():
                    app.execute(
                        """
                        INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
                        VALUES ('tenant-a', 'user-b', 'rls-proof-forged', '{}'::jsonb)
                        """
                    )

        with app.transaction():
            _set_identity(app, "tenant-a", "user-b")
            assert app.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%' ORDER BY key"
            ).fetchall() == [("rls-proof-b",)]

        with app.transaction():
            assertion = _signer().issue(tenant_id="tenant-a", subject_id="user-a")
            set_postgres_tenant_assertion(
                app.cursor(), assertion.rsplit(".", 1)[0] + "." + ("0" * 64)
            )
            assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0

        with app.transaction():
            expired = _signer().issue(
                tenant_id="tenant-b", subject_id="user-c", now=int(time.time()) - 120
            )
            set_postgres_tenant_assertion(app.cursor(), expired)
            assert app.execute("SELECT count(*) FROM controlador_tenant_state").fetchone()[0] == 0


def test_request_scoped_connection_factory_enforces_signed_identity_against_real_rls():
    _prepare_schema()

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    scoped_factory = PostgresTenantAssertionConnectionFactory(AppFactory())
    assert current_postgres_tenant_assertion() is None
    with pytest.raises(RuntimeError, match="outside an authenticated tenant request"):
        scoped_factory()

    assertion = _signer().issue(tenant_id="tenant-a", subject_id="user-a")
    with postgres_tenant_assertion_scope(assertion):
        connection = scoped_factory()
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%' ORDER BY key"
            )
            assert cursor.fetchall() == [("rls-proof-a",)]
            connection.commit()
            cursor.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%' ORDER BY key"
            )
            assert cursor.fetchall() == [("rls-proof-a",)]
            connection.rollback()
        finally:
            connection.close()
    assert current_postgres_tenant_assertion() is None


def test_assistant_and_fiscal_ownership_bindings_enforce_same_tenant_subject():
    _prepare_schema()
    with psycopg.connect(APP_DSN) as app:
        with app.transaction():
            _set_identity(app, "tenant-a", "user-a")
            assert app.execute(
                "SELECT id FROM controlador_assistant_conversations WHERE id LIKE 'rls-conversation-%' ORDER BY id"
            ).fetchall() == [("rls-conversation-a",)]
            assert app.execute(
                """
                SELECT message.content
                FROM controlador_assistant_messages AS message
                JOIN controlador_assistant_conversations AS conversation
                  ON conversation.id=message.conversation_id
                WHERE conversation.id LIKE 'rls-conversation-%'
                """
            ).fetchall() == [("private message",)]
            assert app.execute(
                "SELECT entry_id FROM controlador_fiscal_reserve_entries WHERE entry_id LIKE 'rls-fiscal-%'"
            ).fetchall() == [("rls-fiscal-a",)]

        with app.transaction():
            _set_identity(app, "tenant-a", "user-b")
            assert app.execute(
                "SELECT id FROM controlador_assistant_conversations WHERE id LIKE 'rls-conversation-%'"
            ).fetchall() == [("rls-conversation-b",)]
            assert app.execute(
                "SELECT entry_id FROM controlador_fiscal_reserve_entries WHERE entry_id LIKE 'rls-fiscal-%'"
            ).fetchall() == [("rls-fiscal-b",)]

        with app.transaction():
            _set_identity(app, "tenant-b", "user-c")
            assert app.execute(
                "SELECT count(*) FROM controlador_assistant_conversations WHERE id LIKE 'rls-conversation-%'"
            ).fetchone()[0] == 0
            assert app.execute(
                "SELECT count(*) FROM controlador_fiscal_reserve_entries WHERE entry_id LIKE 'rls-fiscal-%'"
            ).fetchone()[0] == 0


def test_leases_identity_tables_and_signing_keys_are_not_open_to_app_role():
    _prepare_schema()
    with psycopg.connect(APP_DSN) as app:
        with app.transaction():
            _set_identity(app, "tenant-a", "user-a")
            for table in DENIED_LEASE_TABLES:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with app.transaction():
                        app.execute(f"SELECT count(*) FROM public.{table}")
            for table in (
                "controlador_tenant_directory",
                "controlador_tenant_memberships",
                "controlador_tenant_membership_audit",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with app.transaction():
                        app.execute(f"SELECT count(*) FROM public.{table}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with app.transaction():
                    app.execute("SELECT secret FROM security.rls_signing_keys")
            for table in ("assistant_owner_bindings", "fiscal_owner_bindings"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with app.transaction():
                        app.execute(f"SELECT count(*) FROM security.{table}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with app.transaction():
                    app.execute(
                        "INSERT INTO controlador_economic_calendar_observations "
                        "(source_id, source_event_id, observed_at, status, impact, payload_json) "
                        "VALUES ('app','forbidden','now','SCHEDULED','HIGH','{}')"
                    )


def test_actual_identity_reader_login_verifies_schema_and_reads_only_membership():
    _prepare_schema()
    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            """
            INSERT INTO controlador_tenant_directory(issuer, tenant_id, status)
            VALUES ('https://identity.example', 'tenant-membership', 'ACTIVE')
            ON CONFLICT (issuer, tenant_id) DO UPDATE SET status='ACTIVE'
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_memberships(issuer, tenant_id, subject_id, status)
            VALUES ('https://identity.example', 'tenant-membership', 'subject-membership', 'ACTIVE')
            ON CONFLICT (issuer, tenant_id, subject_id) DO UPDATE SET status='ACTIVE'
            """
        )

    # Verify the SECURITY DEFINER owner can see the exact rows under forced RLS.
    # This separates a policy/grant defect from a function-definition defect.
    with psycopg.connect(OWNER_DSN) as verifier_probe:
        verifier_probe.execute("SET ROLE controlador_identity_verifier")
        visible = verifier_probe.execute(
            "SELECT count(*) FROM public.controlador_tenant_directory "
            "WHERE issuer=%s AND tenant_id=%s AND status='ACTIVE'",
            ("https://identity.example", "tenant-membership"),
        ).fetchone()[0]
        visible_members = verifier_probe.execute(
            "SELECT count(*) FROM public.controlador_tenant_memberships "
            "WHERE issuer=%s AND tenant_id=%s AND subject_id=%s AND status='ACTIVE'",
            ("https://identity.example", "tenant-membership", "subject-membership"),
        ).fetchone()[0]
        assert (visible, visible_members) == (1, 1), (
            "identity verifier cannot see active membership rows under forced RLS: "
            f"directory={visible}, memberships={visible_members}"
        )

    # Exercise the SQL SECURITY DEFINER function directly before the Python
    # store path. This distinguishes a function/ACL defect from a store or
    # connection-factory defect when the restricted login is used.
    with psycopg.connect(IDENTITY_DSN) as identity_probe:
        direct_membership = identity_probe.execute(
            "SELECT security.is_active_membership(%s,%s,%s)",
            ("https://identity.example", "tenant-membership", "subject-membership"),
        ).fetchone()[0]
        function_facts = identity_probe.execute(
            """
            SELECT
                pg_get_userbyid(p.proowner),
                p.prosecdef,
                p.prosrc,
                has_table_privilege('controlador_identity_verifier',
                    'public.controlador_tenant_directory', 'SELECT'),
                has_table_privilege('controlador_identity_verifier',
                    'public.controlador_tenant_memberships', 'SELECT')
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid=p.pronamespace
            WHERE n.nspname='security'
              AND p.proname='is_active_membership'
            """
        ).fetchone()
        assert direct_membership is True, (
            "identity SECURITY DEFINER membership lookup returned false "
            "for a verified active membership; "
            f"function_facts={function_facts!r}"
        )

    from security.postgres_tenant_membership import PostgresTenantMembershipStore

    class IdentityFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(IDENTITY_DSN)

    store = PostgresTenantMembershipStore(IdentityFactory())
    store.initialize_schema()
    assert store.is_active(
        issuer="https://identity.example",
        tenant_id="tenant-membership",
        subject_id="subject-membership",
    ) is True
    assert store.is_active(
        issuer="https://identity.example",
        tenant_id="tenant-membership",
        subject_id="missing-subject",
    ) is False

    with psycopg.connect(IDENTITY_DSN) as identity:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SELECT count(*) FROM controlador_tenant_state")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SELECT count(*) FROM controlador_tenant_memberships")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SELECT count(*) FROM controlador_tenant_directory")


def test_identity_reader_cannot_access_tenant_rows_and_app_cannot_assume_identity_role():
    _prepare_schema()
    # Exercise the actual restricted login. An owner/superuser can SET ROLE
    # to almost anything and therefore cannot prove that the runtime login
    # is prevented from assuming the internal verifier role.
    with psycopg.connect(IDENTITY_DSN) as identity:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SELECT count(*) FROM controlador_tenant_memberships")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SELECT count(*) FROM controlador_tenant_directory")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SET ROLE controlador_identity_verifier")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with identity.transaction():
                identity.execute("SELECT count(*) FROM controlador_tenant_state")
    with psycopg.connect(APP_DSN) as app:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with app.transaction():
                app.execute("SET ROLE controlador_identity_reader")


def test_migration_and_runtime_verification_respect_non_public_search_path():
    _prepare_schema()
    schema_name = "rls_schema_isolation_test"
    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}"')
        owner.execute(f'GRANT USAGE ON SCHEMA "{schema_name}" TO controlador_app')

    class SchemaOwnerFactory:
        shared_database = True
        production_durable = True

        def __call__(self):
            return psycopg.connect(
                OWNER_DSN,
                options=f"-c search_path={schema_name}",
            )

    class SchemaAppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(
                APP_DSN,
                options=f"-c search_path={schema_name}",
            )

    PostgresTenantStorage(SchemaOwnerFactory()).initialize_schema()
    report = PostgresTenantStorage(SchemaAppFactory()).verify_schema()
    assert report["schema_verified"] is True
    assert report["table_count"] == 35

    with psycopg.connect(
        OWNER_DSN,
        options=f"-c search_path={schema_name}",
    ) as owner:
        owner.execute(
            """
            INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
            VALUES ('schema-tenant', 'schema-user', 'schema-proof', '{"ok":true}')
            ON CONFLICT (tenant_id, subject_id, key) DO UPDATE
            SET value_json=EXCLUDED.value_json
            """
        )

    class ScopedSchemaFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(
                APP_DSN,
                options=f"-c search_path={schema_name}",
            )

    with postgres_tenant_assertion_scope(
        _signer().issue(tenant_id="schema-tenant", subject_id="schema-user")
    ):
        connection = PostgresTenantAssertionConnectionFactory(ScopedSchemaFactory())()
        try:
            assert connection.execute(
                "SELECT key FROM controlador_tenant_state WHERE key='schema-proof'"
            ).fetchone() == ("schema-proof",)
        finally:
            connection.close()
