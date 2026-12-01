from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

import pytest

psycopg = pytest.importorskip("psycopg")

from security.postgres_tenant_assertion import PostgresTenantAssertionSigner, set_postgres_tenant_assertion


@pytest.mark.skipif(
    not os.getenv("CONTROLADOR_TEST_POSTGRES_DSN") or not os.getenv("CONTROLADOR_TEST_APP_DSN"),
    reason="requires isolated PostgreSQL owner and restricted application DSNs",
)
def test_signed_assertion_blocks_guc_tenant_spoofing():
    owner_dsn = os.environ["CONTROLADOR_TEST_POSTGRES_DSN"]
    app_dsn = os.environ["CONTROLADOR_TEST_APP_DSN"]
    secret = bytes.fromhex(os.environ["CONTROLADOR_TEST_RLS_SECRET_HEX"])
    signer = PostgresTenantAssertionSigner(
        key_id="ci-key",
        secret=secret,
        audience="controlador-postgres-rls",
        issuer="https://identity.example",
        ttl_seconds=60,
    )

    with psycopg.connect(owner_dsn) as owner:
        owner.execute("DELETE FROM public.ecosystem_records WHERE record_id LIKE 'signed-rls-%'")
        owner.execute(
            """
            INSERT INTO public.ecosystem_records(tenant_id, record_id, payload)
            VALUES ('tenant-a', 'signed-rls-a', '{"owner":"a"}'),
                   ('tenant-b', 'signed-rls-b', '{"owner":"b"}')
            """
        )
        owner.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES ('ci-key', %s, 'https://identity.example', TRUE)
            ON CONFLICT (key_id) DO UPDATE SET secret=EXCLUDED.secret, issuer=EXCLUDED.issuer, active=TRUE
            """,
            (secret,),
        )

    with psycopg.connect(app_dsn) as app:
        with app.transaction():
            assertion_a = signer.issue(tenant_id="tenant-a", subject_id="user-a")
            set_postgres_tenant_assertion(app.cursor(), assertion_a)
            assert app.execute(
                "SELECT record_id FROM public.ecosystem_records ORDER BY record_id"
            ).fetchall() == [("signed-rls-a",)]

        with app.transaction():
            # Legacy GUC alone grants no visibility.
            app.execute("SELECT set_config('app.tenant_id', 'tenant-b', true)")
            assert app.execute("SELECT count(*) FROM public.ecosystem_records").fetchone()[0] == 0

        with app.transaction():
            # Changing the legacy GUC has no authority under the signed policy.
            assertion_a = signer.issue(tenant_id="tenant-a", subject_id="user-a")
            set_postgres_tenant_assertion(app.cursor(), assertion_a)
            app.execute("SELECT set_config('app.tenant_id', 'tenant-b', true)")
            assert app.execute(
                "SELECT record_id FROM public.ecosystem_records ORDER BY record_id"
            ).fetchall() == [("signed-rls-a",)]
            updated = app.execute(
                "UPDATE public.ecosystem_records SET payload='{}'::jsonb "
                "WHERE tenant_id='tenant-b' AND record_id='signed-rls-b'"
            )
            assert updated.rowcount == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("SELECT secret FROM security.rls_signing_keys")

        with app.transaction():
            # A fabricated assertion cannot select tenant B.
            set_postgres_tenant_assertion(
                app.cursor(),
                assertion_a.rsplit(".", 1)[0] + "." + ("0" * 64),
            )
            assert app.execute(
                "SELECT count(*) FROM public.ecosystem_records"
            ).fetchone()[0] == 0

        with app.transaction():
            # A correctly signed assertion with a missing audience must fail closed.
            claims_part = assertion_a.split(".", 1)[0]
            claims = json.loads(base64.urlsafe_b64decode(
                claims_part + "=" * ((4 - len(claims_part) % 4) % 4)
            ))
            claims.pop("aud", None)
            payload = base64.urlsafe_b64encode(
                json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
            ).rstrip(b"=").decode("ascii")
            signature = hmac.new(secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
            set_postgres_tenant_assertion(app.cursor(), payload + "." + signature)
            assert app.execute(
                "SELECT count(*) FROM public.ecosystem_records"
            ).fetchone()[0] == 0

        with app.transaction():
            # Expired assertion fails closed.
            expired = signer.issue(
                tenant_id="tenant-b", subject_id="user-b", now=int(time.time()) - 120
            )
            set_postgres_tenant_assertion(app.cursor(), expired)
            assert app.execute(
                "SELECT count(*) FROM public.ecosystem_records"
            ).fetchone()[0] == 0

    with psycopg.connect(owner_dsn) as owner:
        owner.execute("DELETE FROM public.ecosystem_records WHERE record_id LIKE 'signed-rls-%'")
        owner.execute("DELETE FROM security.rls_signing_keys WHERE key_id='ci-key'")
