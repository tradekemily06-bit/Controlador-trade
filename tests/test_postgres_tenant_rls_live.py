from __future__ import annotations

import os

import pytest

psycopg = pytest.importorskip("psycopg")

from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
from security.postgres_tenant_rls_migrations import (
    _DENY_UNTIL_MODELLED_TABLES,
    _TENANT_SUBJECT_TABLES,
    tenant_rls_migrations,
)


OWNER_DSN = os.getenv("CONTROLADOR_PG_RLS_OWNER_DSN", "")
APP_DSN = os.getenv("CONTROLADOR_PG_RLS_APP_DSN", "")
IDENTITY_DSN = os.getenv("CONTROLADOR_PG_RLS_IDENTITY_DSN", "")
ADMIN_DSN = os.getenv("CONTROLADOR_PG_RLS_ADMIN_DSN", "")
AUDIT_DSN = os.getenv("CONTROLADOR_PG_RLS_AUDIT_DSN", "")
pytestmark = pytest.mark.skipif(
    not all((OWNER_DSN, APP_DSN, IDENTITY_DSN, ADMIN_DSN, AUDIT_DSN)),
    reason="set owner, app, identity and admin DSNs for live PostgreSQL 16 proof",
)

ISSUER = "https://issuer.example.test"
AUDIENCE = "controlador-postgres-rls"
KEY_ID = "ci-test-key"
SECRET = b"ci-only-postgres-rls-test-key-32-bytes-minimum!!"


def _all_tables():
    return tuple(_TENANT_SUBJECT_TABLES) + tuple(_DENY_UNTIL_MODELLED_TABLES) + (
        "controlador_tenant_directory",
        "controlador_tenant_memberships",
        "controlador_tenant_membership_audit",
        "controlador_economic_calendar_observations",
    )


def _reset_database():
    with psycopg.connect(OWNER_DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP EXTENSION IF EXISTS pgcrypto CASCADE")
            cur.execute("DROP SCHEMA IF EXISTS security CASCADE")
            for table in _all_tables():
                cur.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")
            cur.execute("DROP ROLE IF EXISTS controlador_rls_verifier")
            cur.execute("DROP ROLE IF EXISTS controlador_app_test")
            cur.execute("DROP ROLE IF EXISTS controlador_identity_test")
            cur.execute("DROP ROLE IF EXISTS controlador_admin_test")
            cur.execute("DROP ROLE IF EXISTS controlador_audit_test")
            cur.execute(
                "CREATE ROLE controlador_app_test LOGIN PASSWORD %s "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS",
                ("ci-only-password",),
            )
            for table in _TENANT_SUBJECT_TABLES:
                cur.execute(
                    f"CREATE TABLE public.{table} "
                    "(tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, payload TEXT)"
                )
                cur.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_app_test"
                )
            for table in _DENY_UNTIL_MODELLED_TABLES:
                cur.execute(f"CREATE TABLE public.{table} (id TEXT, owner_id TEXT, payload TEXT)")
                cur.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_app_test"
                )
            cur.execute(
                "CREATE TABLE public.controlador_tenant_directory ("
                "issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, status TEXT NOT NULL, "
                "PRIMARY KEY (issuer,tenant_id))"
            )
            cur.execute(
                "CREATE TABLE public.controlador_tenant_memberships ("
                "issuer TEXT NOT NULL, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, "
                "status TEXT NOT NULL, PRIMARY KEY (issuer,tenant_id,subject_id), "
                "FOREIGN KEY (issuer,tenant_id) REFERENCES public.controlador_tenant_directory(issuer,tenant_id))"
            )
            cur.execute(
                "CREATE TABLE public.controlador_tenant_membership_audit ("
                "audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, issuer TEXT, "
                "tenant_id TEXT, subject_id TEXT, action TEXT, actor_subject TEXT, details_json JSONB)"
            )
            cur.execute(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON public.controlador_tenant_directory, "
                "public.controlador_tenant_memberships, public.controlador_tenant_membership_audit "
                "TO controlador_app_test"
            )
            cur.execute(
                "CREATE TABLE public.controlador_economic_calendar_observations "
                "(source_id TEXT, source_event_id TEXT, observed_at TEXT, payload_json TEXT)"
            )
            cur.execute(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON "
                "public.controlador_economic_calendar_observations TO controlador_app_test"
            )


def _apply_migration_and_key():
    with psycopg.connect(OWNER_DSN) as conn:
        with conn.cursor() as cur:
            for migration in tenant_rls_migrations():
                for statement in migration.statements:
                    cur.execute(statement)
            cur.execute(
                "CREATE ROLE controlador_identity_test LOGIN PASSWORD %s "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS",
                ("ci-identity-password",),
            )
            cur.execute("GRANT controlador_identity_reader TO controlador_identity_test")
            cur.execute(
                "CREATE ROLE controlador_admin_test LOGIN PASSWORD %s "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS",
                ("ci-admin-password",),
            )
            cur.execute("GRANT controlador_membership_admin TO controlador_admin_test")
            cur.execute(
                "CREATE ROLE controlador_audit_test LOGIN PASSWORD %s "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS",
                ("ci-audit-password",),
            )
            cur.execute("GRANT controlador_audit_reader TO controlador_audit_test")
            cur.execute(
                "INSERT INTO security.rls_signing_keys(key_id,secret,issuer,active) "
                "VALUES (%s,%s,%s,TRUE)",
                (KEY_ID, SECRET, ISSUER),
            )
        conn.commit()


def _signer(*, audience: str = AUDIENCE, ttl: int = 60):
    return PostgresTenantAssertionSigner(
        key_id=KEY_ID, secret=SECRET, audience=audience, issuer=ISSUER, ttl_seconds=ttl
    )


def _app_connection():
    return psycopg.connect(APP_DSN)


def _identity_connection():
    return psycopg.connect(IDENTITY_DSN)


def _admin_connection():
    return psycopg.connect(ADMIN_DSN)


def _audit_connection():
    return psycopg.connect(AUDIT_DSN)


def test_live_postgres_rls_restricts_tenant_and_subject_and_denies_unmodelled_tables():
    _reset_database()
    _apply_migration_and_key()

    with psycopg.connect(OWNER_DSN) as owner:
        with owner.cursor() as cur:
            cur.execute(
                "INSERT INTO public.controlador_tenant_state(tenant_id,subject_id,payload) "
                "VALUES ('tenant-a','alice','a-alice'),('tenant-a','bob','a-bob'),('tenant-b','alice','b-alice')"
            )
            cur.execute(
                "INSERT INTO public.controlador_tenant_directory(issuer,tenant_id,status) "
                "VALUES (%s,'tenant-a','ACTIVE')",
                (ISSUER,),
            )
            cur.execute(
                "INSERT INTO public.controlador_tenant_memberships(issuer,tenant_id,subject_id,status) "
                "VALUES (%s,'tenant-a','alice','ACTIVE')",
                (ISSUER,),
            )
            cur.execute(
                "INSERT INTO public.controlador_economic_calendar_observations "
                "(source_id,source_event_id,observed_at,payload_json) VALUES ('official','event-1','now','{}')"
            )
        owner.commit()

    with psycopg.connect(OWNER_DSN) as owner:
        with owner.cursor() as cur:
            cur.execute(
                "SELECT rolcanlogin, rolsuper, rolbypassrls FROM pg_roles "
                "WHERE rolname='controlador_rls_verifier'"
            )
            assert cur.fetchone() == (False, False, False)
            cur.execute(
                "SELECT count(*) FROM pg_policies WHERE schemaname='public' "
                "AND policyname='controlador_tenant_subject_rls'"
            )
            assert cur.fetchone()[0] == len(_TENANT_SUBJECT_TABLES)
            cur.execute(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='public' AND c.relname = ANY(%s) "
                "AND c.relrowsecurity AND c.relforcerowsecurity",
                (list(_all_tables()),),
            )
            assert cur.fetchone()[0] == len(_all_tables())

    signer = _signer()
    assertion = signer.issue(tenant_id="tenant-a", subject_id="alice")
    with _app_connection() as app:
        with app.cursor() as cur:
            cur.execute("SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")
            current_user, is_superuser, bypass = cur.fetchone()
            assert current_user == "controlador_app_test"
            assert is_superuser is False
            assert bypass is False
            cur.execute(
                "SELECT pg_has_role(current_user,'controlador_identity_reader','member')"
            )
            assert cur.fetchone()[0] is False
            cur.execute("SELECT set_config('app.tenant_assertion', %s, true)", (assertion,))
            cur.execute("SELECT payload FROM public.controlador_tenant_state ORDER BY payload")
            assert [row[0] for row in cur.fetchall()] == ["a-alice"]
            # Mutable legacy scope settings cannot override the signed assertion.
            cur.execute("SELECT set_config('app.tenant_id', 'tenant-b', true)")
            cur.execute("SELECT set_config('app.subject_id', 'bob', true)")
            cur.execute("SELECT payload FROM public.controlador_tenant_state")
            assert [row[0] for row in cur.fetchall()] == ["a-alice"]
            cur.execute(
                "UPDATE public.controlador_tenant_state SET payload='tampered' "
                "WHERE tenant_id='tenant-b' AND subject_id='alice'"
            )
            assert cur.rowcount == 0
            cur.execute("SAVEPOINT before_cross_tenant_insert")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "INSERT INTO public.controlador_tenant_state(tenant_id,subject_id,payload) "
                    "VALUES ('tenant-b','alice','cross-tenant-write')"
                )
            cur.execute("ROLLBACK TO SAVEPOINT before_cross_tenant_insert")
            cur.execute(
                "SELECT payload FROM public.controlador_economic_calendar_observations"
            )
            assert len(cur.fetchall()) == 1
        app.rollback()

    # A valid signature for another subject in the same tenant is isolated too.
    with _app_connection() as app:
        with app.cursor() as cur:
            cur.execute(
                "SELECT set_config('app.tenant_assertion', %s, true)",
                (signer.issue(tenant_id="tenant-a", subject_id="bob"),),
            )
            cur.execute("SELECT payload FROM public.controlador_tenant_state")
            assert [row[0] for row in cur.fetchall()] == ["a-bob"]
        app.rollback()

    # Invalid/forged and absent assertions reveal no tenant rows.
    forged = assertion[:-1] + ("0" if assertion[-1] != "0" else "1")
    for supplied in (forged, "", signer.issue(tenant_id="tenant-a", subject_id="alice", now=1), _signer(audience="wrong-audience").issue(tenant_id="tenant-a", subject_id="alice")):
        with _app_connection() as app:
            with app.cursor() as cur:
                cur.execute("SELECT set_config('app.tenant_assertion', %s, true)", (supplied,))
                cur.execute("SELECT payload FROM public.controlador_tenant_state")
                assert cur.fetchall() == []
            app.rollback()

    # Assistant, fiscal and shared lease tables have no permissive policy yet.
    for table in _DENY_UNTIL_MODELLED_TABLES:
        with _app_connection() as app:
            with app.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.tenant_assertion', %s, true)", (assertion,)
                )
                cur.execute(f"SELECT * FROM public.{table}")
                assert cur.fetchall() == []
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(f"INSERT INTO public.{table}(id,payload) VALUES ('x','x')")
            app.rollback()

    # Identity lookup is a separate read-only role, not the tenant data role.
    with _identity_connection() as identity:
        with identity.cursor() as cur:
            cur.execute(
                "SELECT member.subject_id FROM public.controlador_tenant_directory tenant "
                "JOIN public.controlador_tenant_memberships member "
                "ON member.issuer=tenant.issuer AND member.tenant_id=tenant.tenant_id "
                "WHERE tenant.issuer=%s AND tenant.tenant_id='tenant-a' "
                "AND tenant.status='ACTIVE' AND member.subject_id='alice' AND member.status='ACTIVE'",
                (ISSUER,),
            )
            assert cur.fetchone() == ("alice",)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "UPDATE public.controlador_tenant_memberships SET status='REVOKED' "
                    "WHERE issuer=%s AND tenant_id='tenant-a' AND subject_id='alice'",
                    (ISSUER,),
                )
        identity.rollback()

    # Membership administration has explicit write scope but no tenant-data access.
    with _admin_connection() as admin:
        with admin.cursor() as cur:
            cur.execute(
                "UPDATE public.controlador_tenant_memberships SET status='REVOKED' "
                "WHERE issuer=%s AND tenant_id='tenant-a' AND subject_id='alice'",
                (ISSUER,),
            )
            assert cur.rowcount == 1
            cur.execute(
                "INSERT INTO public.controlador_tenant_membership_audit "
                "(issuer,tenant_id,subject_id,action,actor_subject,details_json) "
                "VALUES (%s,'tenant-a','alice','TEST_REVOKED','operator','{}'::jsonb)",
                (ISSUER,),
            )
        admin.commit()

    # Admin role cannot access tenant business data.
    with _admin_connection() as admin:
        with admin.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT * FROM public.controlador_tenant_state")
        admin.rollback()

    # The ordinary app role cannot use the control-plane tables.
    for table in (
        "controlador_tenant_directory",
        "controlador_tenant_memberships",
        "controlador_tenant_membership_audit",
    ):
        with _app_connection() as app:
            with app.cursor() as cur:
                cur.execute(f"SELECT * FROM public.{table}")
                assert cur.fetchall() == []
            app.rollback()

    # The audit reader can read append-only membership history but cannot write it.
    with _audit_connection() as audit:
        with audit.cursor() as cur:
            cur.execute("SELECT action FROM public.controlador_tenant_membership_audit")
            assert cur.fetchall() == [("TEST_REVOKED",)]
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "INSERT INTO public.controlador_tenant_membership_audit "
                    "(issuer,tenant_id,action,actor_subject,details_json) "
                    "VALUES (%s,'tenant-a','FORBIDDEN','auditor','{}'::jsonb)",
                    (ISSUER,),
                )
        audit.rollback()

    # App cannot read signing material, even when it knows the schema/table names.
    with _app_connection() as app:
        with app.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT secret FROM security.rls_signing_keys")
        app.rollback()
