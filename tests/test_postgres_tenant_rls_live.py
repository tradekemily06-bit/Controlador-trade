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
pytestmark = pytest.mark.skipif(
    not OWNER_DSN or not APP_DSN,
    reason="set CONTROLADOR_PG_RLS_OWNER_DSN and CONTROLADOR_PG_RLS_APP_DSN for live PostgreSQL 16 proof",
)

ISSUER = "https://issuer.example.test"
AUDIENCE = "controlador-postgres-rls"
KEY_ID = "ci-test-key"
SECRET = b"ci-only-postgres-rls-test-key-32-bytes-minimum!!"


def _all_tables():
    return tuple(_TENANT_SUBJECT_TABLES) + tuple(_DENY_UNTIL_MODELLED_TABLES) + (
        "controlador_economic_calendar_observations",
    )


def _reset_database():
    with psycopg.connect(OWNER_DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DROP EXTENSION IF EXISTS pgcrypto CASCADE")
            cur.execute("DROP SCHEMA IF EXISTS security CASCADE")
            cur.execute("DROP ROLE IF EXISTS controlador_rls_verifier")
            cur.execute("DROP ROLE IF EXISTS controlador_app_test")
            for table in _all_tables():
                cur.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")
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
                "AND policyname LIKE 'controlador_tenant_%_tenant_subject_rls'"
            )
            assert cur.fetchone()[0] >= 1
            cur.execute(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='public' AND c.relname = ANY(%s) "
                "AND c.relrowsecurity AND c.relforcerowsecurity",
                (list(_TENANT_SUBJECT_TABLES + _DENY_UNTIL_MODELLED_TABLES + (
                    "controlador_economic_calendar_observations",
                )),),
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
    for supplied in (forged, ""):
        with _app_connection() as app:
            with app.cursor() as cur:
                cur.execute("SELECT set_config('app.tenant_assertion', %s, true)", (supplied,))
                cur.execute("SELECT payload FROM public.controlador_tenant_state")
                assert cur.fetchall() == []
            app.rollback()

    # Assistant, fiscal, identity and shared lease tables have no permissive
    # policy yet. Even though the restricted role has table grants, RLS denies.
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

    # App cannot read signing material, even when it knows the schema/table names.
    with _app_connection() as app:
        with app.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT secret FROM security.rls_signing_keys")
        app.rollback()
