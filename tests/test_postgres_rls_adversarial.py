from __future__ import annotations

import os

import pytest

psycopg = pytest.importorskip("psycopg")


DSN = os.environ["CONTROLADOR_TEST_POSTGRES_DSN"]


def test_runtime_role_is_restricted_but_can_spoof_current_tenant_setting():
    """Prove the current GUC-based policy is not an identity boundary.

    This test intentionally demonstrates the vulnerability in migration 0001:
    the restricted application role can change app.tenant_id and then read or
    update another tenant's rows. A passing test means the exploit was reproduced,
    not that tenant isolation is production-ready.
    """
    with psycopg.connect(DSN) as owner:
        owner.execute(
            """
            INSERT INTO public.ecosystem_records (tenant_id, record_id, payload)
            VALUES
              ('tenant-a', 'rls-proof-a', '{"owner":"tenant-a"}'::jsonb),
              ('tenant-b', 'rls-proof-b', '{"owner":"tenant-b"}'::jsonb)
            ON CONFLICT (tenant_id, record_id)
            DO UPDATE SET payload = EXCLUDED.payload
            """
        )

    with psycopg.connect(os.environ["CONTROLADOR_TEST_APP_DSN"]) as app:
        role = app.execute(
            """
            SELECT r.rolsuper, r.rolbypassrls,
                   pg_has_role(current_user, 'postgres', 'MEMBER')
            FROM pg_roles AS r
            WHERE r.rolname = current_user
            """
        ).fetchone()
        assert role == (False, False, False)

        # With no tenant context, FORCE RLS denies visibility.
        assert app.execute(
            "SELECT count(*) FROM public.ecosystem_records"
        ).fetchone()[0] == 0

        # Intended application behavior for tenant A.
        app.execute("SELECT set_config('app.tenant_id', 'tenant-a', true)")
        rows = app.execute(
            "SELECT record_id FROM public.ecosystem_records ORDER BY record_id"
        ).fetchall()
        assert rows == [("rls-proof-a",)]

        # Adversarial behavior: the same restricted DB role can choose tenant B.
        app.execute("SELECT set_config('app.tenant_id', 'tenant-b', true)")
        rows = app.execute(
            "SELECT record_id FROM public.ecosystem_records ORDER BY record_id"
        ).fetchall()
        assert rows == [("rls-proof-b",)]

        # The same spoofed context also passes WITH CHECK for cross-tenant writes.
        app.execute(
            """
            UPDATE public.ecosystem_records
            SET payload = '{"modified_by":"spoofed-tenant-a"}'::jsonb
            WHERE tenant_id = 'tenant-b' AND record_id = 'rls-proof-b'
            """
        )
        assert app.execute("SELECT count(*) FROM public.ecosystem_records").fetchone()[0] == 1

    with psycopg.connect(DSN) as owner:
        payload = owner.execute(
            """
            SELECT payload->>'modified_by'
            FROM public.ecosystem_records
            WHERE tenant_id = 'tenant-b' AND record_id = 'rls-proof-b'
            """
        ).fetchone()[0]
        assert payload == "spoofed-tenant-a"
        owner.execute(
            """
            DELETE FROM public.ecosystem_records
            WHERE record_id IN ('rls-proof-a', 'rls-proof-b')
            """
        )
