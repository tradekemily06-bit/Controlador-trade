from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
import time

import pytest

psycopg = pytest.importorskip("psycopg")

from security.tenant_context import TenantContext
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
WORKER_DSN = os.getenv("CONTROLADOR_TEST_WORKER_DSN")
WORKER_DATA_DSN = os.getenv("CONTROLADOR_TEST_WORKER_DATA_DSN")
WORKER_SECRET_HEX = os.getenv("CONTROLADOR_TEST_WORKER_SECRET_HEX")
SECRET_HEX = os.getenv("CONTROLADOR_TEST_RLS_SECRET_HEX")


class _AttestedTestFactory:
    """CI-only schema owner factory; never use this attestation in production."""

    shared_database = True
    production_durable = True
    schema_migrations_allowed = True

    def __call__(self):
        return psycopg.connect(OWNER_DSN)


pytestmark = pytest.mark.skipif(
    not OWNER_DSN or not APP_DSN or not IDENTITY_DSN or not WORKER_DSN or not WORKER_DATA_DSN or not WORKER_SECRET_HEX or not SECRET_HEX,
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

LEASE_TABLES = (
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
            INSERT INTO public.controlador_assistant_conversations
                (id, owner, title, tenant_id, subject_id)
            VALUES
              ('rls-conversation-a', 'assistant-owner-a', 'A', 'tenant-a', 'user-a'),
              ('rls-conversation-b', 'assistant-owner-b', 'B', 'tenant-a', 'user-b')
            ON CONFLICT (id) DO UPDATE
            SET owner=EXCLUDED.owner, title=EXCLUDED.title,
                tenant_id=EXCLUDED.tenant_id, subject_id=EXCLUDED.subject_id
            """
        )
        owner.execute(
            "DELETE FROM public.controlador_assistant_messages WHERE conversation_id IN ('rls-conversation-a', 'rls-conversation-b')"
        )
        owner.execute(
            """
            INSERT INTO public.controlador_assistant_messages
                (conversation_id, role, content, tenant_id, subject_id)
            SELECT id, 'user', 'private message', tenant_id, subject_id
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



def test_postgres_learning_event_append_is_concurrency_safe_and_idempotent():
    _prepare_schema()

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    storage = PostgresTenantStorage(
        PostgresTenantAssertionConnectionFactory(AppFactory())
    )
    context = TenantContext("tenant-a", "user-a")
    key = "learning-event-idempotency-proof"
    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            "DELETE FROM controlador_tenant_state WHERE tenant_id=%s AND subject_id=%s AND key=%s",
            (context.tenant_id, context.subject_id, key),
        )

    def append(item):
        assertion = _signer().issue(
            tenant_id=context.tenant_id, subject_id=context.subject_id
        )
        with postgres_tenant_assertion_scope(assertion):
            return storage.append_idempotent_list_item(
                context, key, item, unique_field="event_id", limit=20,
            )

    first = {"event_id": "event-a", "statement": "same content"}
    second = {"event_id": "event-b", "statement": "same content"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(append, (first, second)))

    assert results == [True, True]
    assert append(first) is False
    with pytest.raises(ValueError, match="event_id already exists with different content"):
        append({"event_id": "event-a", "statement": "changed content"})

    assertion = _signer().issue(
        tenant_id=context.tenant_id, subject_id=context.subject_id
    )
    with postgres_tenant_assertion_scope(assertion):
        stored = storage.get(context, key)
    assert stored == [first, second] or stored == [second, first]

    other_context = TenantContext("tenant-a", "user-b")
    other_assertion = _signer().issue(
        tenant_id=other_context.tenant_id, subject_id=other_context.subject_id
    )
    with postgres_tenant_assertion_scope(other_assertion):
        assert storage.get(other_context, key) is None


def test_all_35_tables_have_an_explicit_security_classification():
    _prepare_schema()
    expected = set(DIRECT_TABLES + LEASE_TABLES + OTHER_PROTECTED_TABLES)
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
        policy_by_table = {}
        for table_name, policy_name, qual, with_check in policies:
            policy_by_table.setdefault(table_name, []).append(
                (policy_name, qual or "", with_check or "")
            )
        for table in DIRECT_TABLES + LEASE_TABLES:
            assert table in policy_by_table
            assert any(
                policy_name == "tenant_subject_isolation"
                and "current_tenant_id" in qual
                and "current_subject_id" in qual
                and "current_tenant_id" in with_check
                and "current_subject_id" in with_check
                for policy_name, qual, with_check in policy_by_table[table]
            )



def test_append_only_ledgers_reject_runtime_mutation_privileges():
    _prepare_schema()
    append_only_tables = (
        "controlador_tenant_strategy_trials",
        "controlador_tenant_strategy_robustness_assessments",
        "controlador_tenant_operation_learning",
        "controlador_economic_calendar_observations",
    )
    runtime_roles = (
        "controlador_app",
        "controlador_background_worker",
        "controlador_timeframe_worker_data",
        "controlador_calendar_ingester",
        "controlador_audit_reader",
        "controlador_identity_reader",
        "controlador_membership_admin",
        "controlador_tenant_provisioner",
        "controlador_rls_verifier",
        "controlador_identity_verifier",
    )
    with psycopg.connect(OWNER_DSN) as owner:
        for table in append_only_tables:
            facts = owner.execute(
                """
                SELECT pg_get_userbyid(c.relowner),
                       has_table_privilege(%s, c.oid, 'TRUNCATE'),
                       has_table_privilege(%s, c.oid, 'UPDATE'),
                       has_table_privilege(%s, c.oid, 'DELETE')
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema() AND c.relname=%s
                """,
                (runtime_roles[0], runtime_roles[0], runtime_roles[0], table),
            ).fetchone()
            assert facts is not None, f"append-only table missing: {table}"
            assert facts[0] not in runtime_roles, (
                f"runtime role owns append-only table {table}: {facts[0]}"
            )
            for role in runtime_roles:
                privileges = owner.execute(
                    """
                    SELECT has_table_privilege(%s, %s, 'TRUNCATE'),
                           has_table_privilege(%s, %s, 'UPDATE'),
                           has_table_privilege(%s, %s, 'DELETE')
                    """,
                    (role, f"{owner.execute('SELECT current_schema()').fetchone()[0]}.{table}",
                     role, f"{owner.execute('SELECT current_schema()').fetchone()[0]}.{table}",
                     role, f"{owner.execute('SELECT current_schema()').fetchone()[0]}.{table}"),
                ).fetchone()
                assert privileges == (False, False, False), (
                    f"{role} has mutation privilege on append-only table {table}: {privileges}"
                )

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    probe_table = "controlador_tenant_operation_learning"
    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            f"GRANT UPDATE ON TABLE public.{probe_table} TO controlador_app"
        )
    try:
        with pytest.raises(
            RuntimeError,
            match="append-only ledger privileges are missing or unsafe",
        ):
            PostgresTenantStorage(AppFactory()).verify_schema()
    finally:
        with psycopg.connect(OWNER_DSN) as owner:
            owner.execute(
                f"REVOKE UPDATE ON TABLE public.{probe_table} FROM controlador_app"
            )

    # A different runtime role must not own an immutable ledger either.
    # PostgreSQL only permits ownership transfer when the executing role can
    # SET ROLE to the new owner and the new owner has CREATE on the schema.
    # Some CI DSNs are intentionally less privileged; skip this mutation probe
    # rather than failing for fixture permissions unrelated to readiness.
    with psycopg.connect(OWNER_DSN) as owner:
        ownership_facts = owner.execute(
            """
            SELECT pg_get_userbyid(c.relowner),
                   pg_has_role(current_user, c.relowner, 'MEMBER'),
                   pg_has_role(current_user, 'controlador_background_worker', 'MEMBER'),
                   has_schema_privilege(
                       'controlador_background_worker', n.oid, 'CREATE'
                   )
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid=c.relnamespace
            WHERE n.nspname=current_schema() AND c.relname=%s
            """,
            (probe_table,),
        ).fetchone()
        assert ownership_facts is not None, f"append-only table missing: {probe_table}"
        original_owner, can_act_as_owner, can_assume_runtime_owner, runtime_can_create = ownership_facts
        if not (can_act_as_owner and can_assume_runtime_owner and runtime_can_create):
            pytest.skip(
                "OWNER_DSN lacks the role-membership/schema privileges required "
                "for the PostgreSQL ownership-transfer probe"
            )
        owner.execute(
            f"ALTER TABLE public.{probe_table} OWNER TO controlador_background_worker"
        )
    try:
        with pytest.raises(
            RuntimeError,
            match="append-only ledger tables are owned by runtime roles",
        ):
            PostgresTenantStorage(AppFactory()).verify_schema()
    finally:
        with psycopg.connect(OWNER_DSN) as owner:
            restore_statement = owner.execute(
                "SELECT format('ALTER TABLE %I.%I OWNER TO %I', 'public', %s, %s)",
                (probe_table, original_owner),
            ).fetchone()[0]
            owner.execute(restore_statement)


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
    assert report["discovered_schema_table_count"] == 37
    assert report["classified_schema_table_count"] == 37
    assert report["unclassified_schema_tables"] == []
    assert report["table_classification"]["controlador_schema_migrations"] == "infrastructure"
    assert report["table_classification"]["controlador_backup_restore_attestation_uses"] == "infrastructure"
    assert report["forced_rls_table_count"] == 35
    assert report["lease_tables_scoped_by_tenant_subject"] is True
    assert report["signing_keys_hidden_from_runtime_role"] is True
    assert report["append_only_ledger_mutations_blocked"] is True

    # A superuser is not an acceptable runtime identity for this verifier.
    with pytest.raises(RuntimeError, match="PostgreSQL tenant RLS schema is incomplete or unsafe"):
        PostgresTenantStorage(_AttestedTestFactory()).verify_schema()


def test_runtime_schema_verification_rejects_unexpected_worker_claim_execute_grant():
    _prepare_schema()

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            "GRANT EXECUTE ON FUNCTION "
            "public.controlador_claim_tenant_connection_timeframe_work(INTEGER) "
            "TO controlador_app"
        )
    try:
        with pytest.raises(
            RuntimeError,
            match="worker claim function ownership or EXECUTE ACL is unsafe",
        ):
            PostgresTenantStorage(AppFactory()).verify_schema()
    finally:
        with psycopg.connect(OWNER_DSN) as owner:
            owner.execute(
                "REVOKE EXECUTE ON FUNCTION "
                "public.controlador_claim_tenant_connection_timeframe_work(INTEGER) "
                "FROM controlador_app"
            )


def test_runtime_schema_verification_rejects_unexpected_security_function_grant():
    _prepare_schema()

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            "GRANT EXECUTE ON FUNCTION security.issue_worker_assertion(TEXT,TEXT,TEXT) "
            "TO controlador_app"
        )
    try:
        with pytest.raises(
            RuntimeError,
            match="security function ownership, SECURITY DEFINER or EXECUTE ACL is unsafe",
        ):
            PostgresTenantStorage(AppFactory()).verify_schema()
    finally:
        with psycopg.connect(OWNER_DSN) as owner:
            owner.execute(
                "REVOKE EXECUTE ON FUNCTION security.issue_worker_assertion(TEXT,TEXT,TEXT) "
                "FROM controlador_app"
            )


def test_runtime_schema_verification_rejects_new_unclassified_tables():
    _prepare_schema()

    class AppFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            return psycopg.connect(APP_DSN)

    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            "CREATE TABLE public.controlador_unclassified_probe (id BIGINT PRIMARY KEY)"
        )
    try:
        with pytest.raises(
            RuntimeError,
            match="unclassified_tables=.*controlador_unclassified_probe",
        ):
            PostgresTenantStorage(AppFactory()).verify_schema()
    finally:
        with psycopg.connect(OWNER_DSN) as owner:
            owner.execute("DROP TABLE IF EXISTS public.controlador_unclassified_probe")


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
            # A different tenant is invisible even when the caller knows its identifiers.
            assert app.execute(
                "SELECT count(*) FROM controlador_tenant_state WHERE tenant_id='tenant-b'"
            ).fetchone()[0] == 0
            assert app.execute(
                "UPDATE controlador_tenant_state SET value_json='{}'::jsonb "
                "WHERE tenant_id='tenant-b' AND subject_id='user-c' AND key='rls-proof-c'"
            ).rowcount == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with app.transaction():
                    app.execute(
                        """
                        INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
                        VALUES ('tenant-b', 'user-c', 'rls-proof-cross-tenant', '{}'::jsonb)
                        """
                    )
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
            _set_identity(app, "tenant-b", "user-c")
            assert app.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%' ORDER BY key"
            ).fetchall() == [("rls-proof-c",)]
            assert app.execute(
                "SELECT count(*) FROM controlador_tenant_state WHERE tenant_id='tenant-a'"
            ).fetchone()[0] == 0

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


    _prepare_schema()
    schema_name = "rls_schema_isolation_test"
    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}"')
        owner.execute(f'GRANT USAGE ON SCHEMA "{schema_name}" TO controlador_app')

    class SchemaOwnerFactory:
        shared_database = True
        production_durable = True
        schema_migrations_allowed = True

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

            # The tenant assertion must be transaction-local. Inspect the raw
            # connection so the scoped wrapper cannot re-inject it for this check.
            with connection._connection.cursor() as raw_cursor:
                raw_cursor.execute(
                    "SELECT security.current_tenant_id(), security.current_subject_id()"
                )
                assert raw_cursor.fetchone() == (None, None)

            cursor.execute(
                "SELECT key FROM controlador_tenant_state WHERE key LIKE 'rls-proof-%' ORDER BY key"
            )
            assert cursor.fetchall() == [("rls-proof-a",)]
            connection.rollback()
            with connection._connection.cursor() as raw_cursor:
                raw_cursor.execute(
                    "SELECT security.current_tenant_id(), security.current_subject_id()"
                )
                assert raw_cursor.fetchone() == (None, None)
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
            app.execute(
                """
                INSERT INTO controlador_tenant_connection_timeframe_processing_lease
                    (tenant_id, subject_id, lease_key, owner_token, expires_at)
                VALUES ('tenant-a', 'user-a', 'lease-proof-a', 'token-a', 4102444800)
                """
            )
            assert app.execute(
                "SELECT lease_key FROM controlador_tenant_connection_timeframe_processing_lease"
            ).fetchall() == [("lease-proof-a",)]
            assert app.execute(
                "SELECT count(*) FROM controlador_tenant_connection_timeframe_processing_lease "
                "WHERE tenant_id='tenant-a' AND subject_id='user-b'"
            ).fetchone()[0] == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with app.transaction():
                    app.execute(
                        """
                        INSERT INTO controlador_tenant_connection_timeframe_processing_lease
                            (tenant_id, subject_id, lease_key, owner_token, expires_at)
                        VALUES ('tenant-a', 'user-b', 'lease-proof-forged', 'token-b', 4102444800)
                        """
                    )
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


def test_background_worker_claims_only_signed_scoped_tasks_without_table_access():
    _prepare_schema()
    with psycopg.connect(OWNER_DSN) as owner:
        owner.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES ('controlador-worker-v1', %s, 'urn:controlador:worker', TRUE)
            ON CONFLICT (key_id) DO UPDATE
            SET secret=EXCLUDED.secret, issuer=EXCLUDED.issuer, active=TRUE
            """,
            (bytes.fromhex(WORKER_SECRET_HEX),),
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_state(tenant_id, subject_id, key, value_json)
            VALUES
                ('tenant-a', 'user-a', 'worker-state', '{"owner":"a"}'),
                ('tenant-a', 'user-b', 'worker-state', '{"owner":"b"}'),
                ('tenant-b', 'user-c', 'worker-state', '{"owner":"c"}')
            ON CONFLICT (tenant_id, subject_id, key) DO UPDATE
            SET value_json=EXCLUDED.value_json
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_connection_timeframe_watch
                (tenant_id, subject_id, connection_id, symbol, timeframe, enabled, created_at)
            VALUES
                ('tenant-a', 'user-a', 'conn-a', 'EURUSD', 'M5', 1, 1),
                ('tenant-a', 'user-b', 'conn-b', 'GBPUSD', 'M5', 1, 1),
                ('tenant-b', 'user-c', 'conn-c', 'USDJPY', 'M5', 1, 1)
            ON CONFLICT (tenant_id, subject_id, connection_id, symbol, timeframe)
            DO UPDATE SET enabled=1
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_market_timeframe_watch_v2
                (tenant_id, subject_id, symbol, timeframe, enabled, created_at)
            VALUES
                ('tenant-a', 'user-a', 'EURUSD', 'M5', 1, 1),
                ('tenant-b', 'user-c', 'USDJPY', 'M15', 1, 1)
            ON CONFLICT (tenant_id, subject_id, symbol, timeframe)
            DO UPDATE SET enabled=1
            """
        )
        owner.execute(
            """
            INSERT INTO controlador_tenant_connection_notification_outbox
                (event_id, tenant_id, subject_id, connection_id, symbol, timeframe,
                 candle_at, result_json, created_at)
            VALUES ('worker-notification-a', 'tenant-a', 'user-a', 'conn-a',
                    'EURUSD', 'M5', '2026-12-01T00:00:00Z', '{}', 1)
            ON CONFLICT (event_id) DO UPDATE SET delivered_at=NULL, dead_at=NULL
            """
        )

    with psycopg.connect(WORKER_DSN) as worker:
        account_jobs = worker.execute(
            "SELECT * FROM controlador_claim_tenant_connection_timeframe_work(%s)",
            (20,),
        ).fetchall()
        assert len(account_jobs) == 3
        market_jobs = worker.execute(
            "SELECT * FROM controlador_claim_market_timeframe_work(%s)",
            (20,),
        ).fetchall()
        assert len(market_jobs) == 2
        notification_owners = worker.execute(
            "SELECT * FROM controlador_claim_tenant_notification_owners(%s)",
            (20,),
        ).fetchall()
        assert len(notification_owners) == 1
        assert notification_owners[0][:2] == ("tenant-a", "user-a")
        assert isinstance(notification_owners[0][2], str)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with worker.transaction():
                worker.execute("SELECT count(*) FROM controlador_tenant_connection_timeframe_watch")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with worker.transaction():
                worker.execute("SELECT count(*) FROM controlador_tenant_connection_timeframe_processing_lease")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with worker.transaction():
                worker.execute("SELECT secret FROM security.rls_signing_keys")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with worker.transaction():
                worker.execute(
                    "SELECT security.issue_worker_assertion('tenant-a','user-a','forged')"
                )

    app_dsn_parts = psycopg.conninfo.conninfo_to_dict(APP_DSN)
    worker_dsn_parts = psycopg.conninfo.conninfo_to_dict(WORKER_DSN)
    worker_data_dsn_parts = psycopg.conninfo.conninfo_to_dict(WORKER_DATA_DSN)

    class AppFactory:
        shared_database = True
        production_durable = False
        database_host = app_dsn_parts.get("host")
        database_name = app_dsn_parts.get("dbname")

        def __call__(self):
            return psycopg.connect(APP_DSN)

    class WorkerFactory:
        shared_database = True
        production_durable = False
        database_host = worker_dsn_parts.get("host")
        database_name = worker_dsn_parts.get("dbname")

        def __call__(self):
            return psycopg.connect(WORKER_DSN)

    class WorkerDataFactory:
        shared_database = True
        production_durable = False
        database_host = worker_data_dsn_parts.get("host")
        database_name = worker_data_dsn_parts.get("dbname")

        def __call__(self):
            return psycopg.connect(WORKER_DATA_DSN)

    from integration.postgres_tenant_connection_timeframe_storage import (
        PostgresTenantConnectionTimeframeStorage,
    )
    from security.postgres_tenant_context import postgres_worker_data_connection_scope

    scoped_factory = PostgresTenantAssertionConnectionFactory(AppFactory())
    storage = PostgresTenantConnectionTimeframeStorage(
        scoped_factory,
        schema_connection_factory=AppFactory(),
        worker_connection_factory=WorkerFactory(),
        worker_data_connection_factory=WorkerDataFactory(),
    )
    storage.initialize_schema()
    assert storage.worker_lease_isolation_verified is True, (
        f"worker readiness failed with {storage.worker_readiness_error!r}"
    )
    account_jobs = storage.claim_tenant_connection_timeframe_work(limit=20)
    market_jobs = storage.claim_market_timeframe_work(limit=20)
    notification_owners = storage.claim_tenant_notification_owners(limit=20)
    assert len(account_jobs) == 3
    assert len(market_jobs) == 2
    assert len(notification_owners) == 1

    # Reuse one physical restricted connection across distinct task identities.
    # Each transaction must install its own signed assertion and leave no identity
    # behind after commit; an unscoped transaction must see no tenant rows.
    with psycopg.connect(WORKER_DATA_DSN) as reused_worker_data:
        for job in account_jobs:
            assertion = job["tenant_assertion"]
            tenant_id = job["tenant_id"]
            subject_id = job["subject_id"]
            with reused_worker_data.transaction():
                set_postgres_tenant_assertion(reused_worker_data.cursor(), assertion)
                scoped_rows = reused_worker_data.execute(
                    "SELECT tenant_id, subject_id FROM controlador_tenant_state "
                    "WHERE key='worker-state' ORDER BY tenant_id, subject_id"
                ).fetchall()
                assert scoped_rows == [(tenant_id, subject_id)]
                assert reused_worker_data.execute(
                    "SELECT count(*) FROM controlador_tenant_state "
                    "WHERE tenant_id <> %s OR subject_id <> %s",
                    (tenant_id, subject_id),
                ).fetchone()[0] == 0
            with reused_worker_data.transaction():
                assert reused_worker_data.execute(
                    "SELECT count(*) FROM controlador_tenant_state WHERE key='worker-state'"
                ).fetchone()[0] == 0

        # Invalid signatures and expired worker assertions must also fail closed.
        sample_assertion = account_jobs[0]["tenant_assertion"]
        payload_part, signature_part = sample_assertion.split(".", 1)
        invalid_assertion = payload_part + "." + ("0" * len(signature_part))
        with reused_worker_data.transaction():
            set_postgres_tenant_assertion(reused_worker_data.cursor(), invalid_assertion)
            assert reused_worker_data.execute(
                "SELECT count(*) FROM controlador_tenant_state WHERE key='worker-state'"
            ).fetchone()[0] == 0

        padding = "=" * (-len(payload_part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_part + padding))
        claims["exp"] = int(time.time()) - 1
        expired_payload = base64.urlsafe_b64encode(
            json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).rstrip(b"=").decode("ascii")
        expired_signature = hmac.new(
            bytes.fromhex(WORKER_SECRET_HEX),
            expired_payload.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        expired_assertion = expired_payload + "." + expired_signature
        with reused_worker_data.transaction():
            set_postgres_tenant_assertion(reused_worker_data.cursor(), expired_assertion)
            assert reused_worker_data.execute(
                "SELECT count(*) FROM controlador_tenant_state WHERE key='worker-state'"
            ).fetchone()[0] == 0

    for job in account_jobs:
        tenant_id = job["tenant_id"]
        subject_id = job["subject_id"]
        connection_id = job["connection_id"]
        assertion = job["tenant_assertion"]
        with postgres_tenant_assertion_scope(assertion), postgres_worker_data_connection_scope():
            worker_connection = storage.connect()
            try:
                visible = worker_connection.execute(
                    "SELECT connection_id FROM controlador_tenant_connection_timeframe_watch "
                    "WHERE connection_id LIKE 'conn-%%' ORDER BY connection_id"
                ).fetchall()
                assert [row["connection_id"] for row in visible] == [connection_id]
                identity_row = worker_connection.execute(
                    "SELECT security.current_tenant_id(), security.current_subject_id()"
                ).fetchone()
                assert (identity_row[0], identity_row[1]) == (tenant_id, subject_id)
                state_rows = worker_connection.execute(
                    "SELECT value_json->>'owner' AS owner FROM controlador_tenant_state WHERE key='worker-state'"
                ).fetchall()
                assert [row["owner"] for row in state_rows] == {
                    "user-a": ["a"],
                    "user-b": ["b"],
                    "user-c": ["c"],
                }[subject_id]
                for forbidden_table in (
                    "controlador_assistant_conversations",
                    "controlador_fiscal_reserve_entries",
                    "controlador_tenant_memberships",
                ):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        with worker_connection._connection.transaction():
                            worker_connection.execute(
                                f"SELECT count(*) FROM {forbidden_table}"
                            )
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with worker_connection._connection.transaction():
                        worker_connection.execute("SELECT secret FROM security.rls_signing_keys")
            finally:
                worker_connection.close()

    with psycopg.connect(APP_DSN) as app:
        acl_diagnostic = app.execute(
            """
            SELECT
                session_user,
                current_user,
                has_function_privilege('controlador_app', procedure.oid, 'EXECUTE'),
                has_function_privilege('controlador_background_worker', procedure.oid, 'EXECUTE'),
                pg_get_userbyid(procedure.proowner),
                procedure.proacl::text,
                pg_has_role('controlador_app', 'controlador_background_worker', 'MEMBER'),
                pg_has_role('controlador_app', 'controlador_background_worker', 'USAGE')
            FROM pg_proc AS procedure
            WHERE procedure.oid = to_regprocedure(
                'controlador_claim_tenant_connection_timeframe_work(integer)'
            )
            """
        ).fetchone()
        assert acl_diagnostic is not None, "worker claim function is missing from the app search path"
        assert acl_diagnostic[2] is False, (
            "application login unexpectedly has EXECUTE on the worker claim function; "
            f"session/current/owner/ACL/membership={acl_diagnostic!r}"
        )
        assert acl_diagnostic[3] is True, (
            "background worker role lacks EXECUTE on the worker claim function; "
            f"session/current/owner/ACL/membership={acl_diagnostic!r}"
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with app.transaction():
                app.execute(
                    "SELECT * FROM controlador_claim_tenant_connection_timeframe_work(10)"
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

    # Prove the NOLOGIN function owner can read exactly the membership source
    # under forced RLS, separately from the restricted runtime login.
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
        assert (visible, visible_members) == (1, 1)

    # Verify the SECURITY DEFINER function through the actual identity login.
    with psycopg.connect(IDENTITY_DSN) as identity_probe:
        direct_membership = identity_probe.execute(
            "SELECT is_active_membership(%s,%s,%s)",
            ("https://identity.example", "tenant-membership", "subject-membership"),
        ).fetchone()[0]
        function_facts = identity_probe.execute(
            """
            SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.prosrc,
                   has_table_privilege('controlador_identity_verifier',
                       'public.controlador_tenant_directory', 'SELECT'),
                   has_table_privilege('controlador_identity_verifier',
                       'public.controlador_tenant_memberships', 'SELECT')
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid=p.pronamespace
            WHERE n.nspname=current_schema() AND p.proname='is_active_membership'
            """
        ).fetchone()
        assert direct_membership is True, f"membership verifier failed: {function_facts!r}"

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
        for table in (
            "controlador_tenant_state",
            "controlador_tenant_memberships",
            "controlador_tenant_directory",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with identity.transaction():
                    identity.execute(f"SELECT count(*) FROM {table}")


def test_identity_reader_cannot_access_tenant_rows_and_app_cannot_assume_identity_role():
    _prepare_schema()
    # Use actual restricted logins; SET ROLE from a superuser is not proof of
    # the permissions granted to the runtime identity connection.
    with psycopg.connect(IDENTITY_DSN) as identity:
        for statement in (
            "SELECT count(*) FROM controlador_tenant_memberships",
            "SELECT count(*) FROM controlador_tenant_directory",
            "SET ROLE controlador_identity_verifier",
            "SELECT count(*) FROM controlador_tenant_state",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with identity.transaction():
                    identity.execute(statement)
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
        schema_migrations_allowed = True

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
