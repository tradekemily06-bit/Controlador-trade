"""PostgreSQL 16 integration tests for provider credential vaults.

The suite uses a real non-owner application role and two tenant identities.
Set POSTGRES_TEST_DSN to a disposable PostgreSQL database.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import shutil
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg import sql

from security.postgres_provider_credential_vaults import (
    PostgresMT5RelayTokenVault,
    PostgresOAuthStateVault,
    PostgresOAuthTokenVault,
)
from security.tenant_context import TenantContext
from security.provider_credential_migration import (
    export_provider_credential_vaults, import_provider_credential_archive,
)

DSN = os.environ.get("POSTGRES_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRES_TEST_DSN is not configured")


class Connections:
    def __init__(self):
        self.items = {}

    def add(self, owner, connection_id, provider, status="PENDING"):
        self.items[(owner.tenant_id, owner.subject_id, connection_id)] = {
            "connection_id": connection_id, "provider_id": provider, "status": status,
        }

    def list_connections(self, owner):
        return [v for (tenant, subject, _), v in self.items.items()
                if tenant == owner.tenant_id and subject == owner.subject_id]


class TestCipher:
    def encrypt(self, plaintext, *, associated_data):
        return {"key_id": "test-kms-key-v1",
                "ciphertext": b"TEST:" + hashlib_sha(associated_data) + b":" + plaintext}

    def decrypt(self, ciphertext, *, key_id, associated_data):
        if key_id != "test-kms-key-v1":
            raise ValueError("unknown key")
        prefix = b"TEST:" + hashlib_sha(associated_data) + b":"
        if not ciphertext.startswith(prefix):
            raise ValueError("AAD mismatch")
        return ciphertext[len(prefix):]


def hashlib_sha(value):
    import hashlib
    return hashlib.sha256(value).digest()


def _fixture():
    migration = (Path(__file__).parent / "postgres_migrations"
                 / "0002_provider_credential_vaults.sql").read_text(encoding="utf-8")
    suffix = uuid.uuid4().hex[:12]
    schema_name = f"credential_test_{suffix}"
    role = f"credential_runtime_{suffix}"
    worker_role = f"credential_worker_{suffix}"
    function_owner = f"credential_fn_owner_{suffix}"
    password = uuid.uuid4().hex
    worker_password = uuid.uuid4().hex
    admin = psycopg.connect(DSN, autocommit=True)
    with admin.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
        cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(password)))
        cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(worker_role), sql.Literal(worker_password)))
        cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN BYPASSRLS").format(
            sql.Identifier(function_owner)))
        cur.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(
            sql.Identifier(schema_name)))
        cur.execute(migration)

        # SECURITY DEFINER functions belong to a dedicated NOLOGIN role.
        cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema_name), sql.Identifier(function_owner)))
        cur.execute(sql.SQL("GRANT SELECT, UPDATE ON controlador_oauth_states TO {}").format(
            sql.Identifier(function_owner)))
        cur.execute(sql.SQL("GRANT SELECT ON controlador_oauth_tokens, "
                            "controlador_mt5_relay_tokens TO {}").format(
            sql.Identifier(function_owner)))
        for signature in (
            "controlador_consume_oauth_state(text)",
            "controlador_resolve_mt5_relay_token(text)",
            "controlador_list_oauth_refresh_owners(integer)",
        ):
            cur.execute(sql.SQL("ALTER FUNCTION {} OWNER TO {}").format(
                sql.SQL(signature), sql.Identifier(function_owner)))
        cur.execute(sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
            sql.Identifier(schema_name), sql.Identifier(function_owner)))

        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
            sql.Identifier(schema_name), sql.Identifier(role), sql.Identifier(worker_role)))
        cur.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON "
                            "controlador_oauth_tokens, controlador_mt5_relay_tokens TO {}").format(
            sql.Identifier(role)))
        cur.execute(sql.SQL("GRANT SELECT, INSERT, DELETE ON controlador_oauth_states TO {}").format(
            sql.Identifier(role)))
        cur.execute(sql.SQL("GRANT EXECUTE ON FUNCTION controlador_consume_oauth_state(text) TO {}").format(
            sql.Identifier(role)))
        cur.execute(sql.SQL("GRANT EXECUTE ON FUNCTION controlador_resolve_mt5_relay_token(text) TO {}").format(
            sql.Identifier(role)))
        cur.execute(sql.SQL("GRANT EXECUTE ON FUNCTION "
                            "controlador_list_oauth_refresh_owners(integer) TO {}").format(
            sql.Identifier(worker_role)))

        cur.execute("SELECT rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = %s",
                    (function_owner,))
        assert cur.fetchone() == (True, False)
        for runtime_role in (role, worker_role):
            cur.execute("SELECT rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = %s",
                        (runtime_role,))
            assert cur.fetchone() == (False, True)
        cur.execute("""
            SELECT pg_get_userbyid(p.proowner)
              FROM pg_proc p
              JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = %s
               AND p.proname IN (
                   'controlador_consume_oauth_state',
                   'controlador_resolve_mt5_relay_token',
                   'controlador_list_oauth_refresh_owners'
               )
        """, (schema_name,))
        assert {row[0] for row in cur.fetchall()} == {function_owner}

    def factory():
        return psycopg.connect(DSN, user=role, password=password,
                               options=f"-c search_path={schema_name},pg_catalog")
    factory.shared_database = True
    factory.production_durable = True

    def worker_factory():
        return psycopg.connect(DSN, user=worker_role, password=worker_password,
                               options=f"-c search_path={schema_name},pg_catalog")
    worker_factory.shared_database = True
    worker_factory.production_durable = True
    return admin, schema_name, role, function_owner, worker_role, factory, worker_factory


def _cleanup(admin, schema, role, function_owner, worker_role):
    with admin.cursor() as cur:
        cur.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}, {}").format(
            sql.Identifier(schema), sql.Identifier(role), sql.Identifier(worker_role)))
        cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(worker_role)))
        cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(function_owner)))
    admin.close()


def test_oauth_state_is_owner_scoped_and_exactly_once_under_concurrency():
    admin, schema, role, function_owner, worker_role, factory, worker_factory = _fixture()
    try:
        owner = TenantContext("tenant-a", "subject-a")
        connections = Connections()
        connection_id = "a" * 32
        connections.add(owner, connection_id, "ctrader_open_api")
        vault = PostgresOAuthStateVault(factory, connections)
        issued = vault.issue(owner, connection_id=connection_id, provider_id="ctrader_open_api")
        assert issued["state_reveal"] == "ONE_TIME"

        barrier = threading.Barrier(8)
        def consume():
            barrier.wait()
            return vault.consume(issued["state"])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: consume(), range(8)))
        successes = [item for item in results if item is not None]
        assert len(successes) == 1
        assert successes[0] == (owner, connection_id, "ctrader_open_api")
        assert vault.consume(issued["state"]) is None

        # The raw state is never persisted.
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("SELECT state_hash FROM controlador_oauth_states")
            stored = cur.fetchone()[0]
        assert stored != issued["state"]
    finally:
        _cleanup(admin, schema, role, function_owner, worker_role)


def test_oauth_token_envelope_and_rls_isolation():
    admin, schema, role, function_owner, worker_role, factory, worker_factory = _fixture()
    try:
        owner_a = TenantContext("tenant-a", "subject-a")
        owner_b = TenantContext("tenant-b", "subject-b")
        connection_id = "b" * 32
        connections = Connections()
        connections.add(owner_a, connection_id, "ctrader_open_api")
        connections.add(owner_b, connection_id, "ctrader_open_api")
        vault = PostgresOAuthTokenVault(
            factory, connections, TestCipher(), refresh_worker_connection_factory=worker_factory
        )
        vault.store(owner_a, connection_id=connection_id, provider_id="ctrader_open_api",
                    token_set={"access_token": "secret-access", "refresh_token": "secret-refresh"},
                    scopes=("accounts", "trading"))
        assert vault.resolve(owner_a, connection_id)["access_token"] == "secret-access"
        assert vault.resolve(owner_b, connection_id) is None
        aad_a = PostgresOAuthTokenVault._aad(owner_a, connection_id, "ctrader_open_api")
        aad_b = PostgresOAuthTokenVault._aad(owner_b, connection_id, "ctrader_open_api")
        envelope = TestCipher().encrypt(b"payload", associated_data=aad_a)
        with pytest.raises(ValueError):
            TestCipher().decrypt(
                envelope["ciphertext"], key_id=envelope["key_id"],
                associated_data=aad_b,
            )
        assert vault.list_refresh_owners() == [owner_a]
        assert vault.revoke(owner_a, connection_id) is True
        assert vault.resolve(owner_a, connection_id) is None
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("SELECT ciphertext FROM controlador_oauth_tokens")
            ciphertext = bytes(cur.fetchone()[0])
        assert b"secret-access" not in ciphertext
    finally:
        _cleanup(admin, schema, role, function_owner, worker_role)


def test_mt5_relay_hash_rotation_revocation_and_cross_tenant_isolation():
    admin, schema, role, function_owner, worker_role, factory, worker_factory = _fixture()
    try:
        owner_a = TenantContext("tenant-a", "subject-a")
        owner_b = TenantContext("tenant-b", "subject-b")
        connection_id = "c" * 32
        connections = Connections()
        connections.add(owner_a, connection_id, "mt5_relay")
        connections.add(owner_b, connection_id, "mt5_relay")
        vault = PostgresMT5RelayTokenVault(factory, connections)
        first = vault.issue(owner_a, connection_id)
        assert vault.resolve(first["relay_token"]) == (owner_a, connection_id)
        second = vault.issue(owner_a, connection_id)
        assert vault.resolve(first["relay_token"]) is None
        assert vault.resolve(second["relay_token"]) == (owner_a, connection_id)

        # Concurrent rotations are serialized by a PostgreSQL advisory xact lock.
        with ThreadPoolExecutor(max_workers=4) as pool:
            rotated = list(pool.map(lambda _: vault.issue(owner_a, connection_id), range(4)))
        active = [item for item in rotated if vault.resolve(item["relay_token"]) is not None]
        assert len(active) == 1
        latest = active[0]
        assert vault.source_id(owner_a, connection_id) == latest["source_id"]
        with pytest.raises(PermissionError):
            vault.source_id(owner_b, connection_id)
        assert vault.revoke(owner_a, connection_id) is True
        assert vault.resolve(latest["relay_token"]) is None
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("SELECT token_hash FROM controlador_mt5_relay_tokens")
            hashes = {r[0] for r in cur.fetchall()}
        assert hashlib_sha(second["relay_token"].encode()).hex() in hashes
    finally:
        _cleanup(admin, schema, role, function_owner, worker_role)


def test_sqlite_credential_archive_dry_run_import_and_idempotent_reconciliation(tmp_path):
    admin, schema, role, function_owner, worker_role, factory, worker_factory = _fixture()
    importer_role = f"credential_import_{uuid.uuid4().hex[:12]}"
    importer_password = uuid.uuid4().hex
    with admin.cursor() as cur:
        cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(importer_role), sql.Literal(importer_password)))
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(schema), sql.Identifier(importer_role)))
        cur.execute(sql.SQL("GRANT SELECT, INSERT ON controlador_oauth_states, "
                            "controlador_oauth_tokens, controlador_mt5_relay_tokens TO {}").format(
            sql.Identifier(importer_role)))

    def importer_factory():
        return psycopg.connect(DSN, user=importer_role, password=importer_password,
                               options=f"-c search_path={schema},pg_catalog")
    try:
        now = datetime.now(timezone.utc)
        expiry = now + timedelta(minutes=10)
        owner = ("tenant-migrate", "subject-migrate")
        state_db = tmp_path / "state.sqlite3"
        token_db = tmp_path / "tokens.sqlite3"
        relay_db = tmp_path / "relay.sqlite3"
        with sqlite3.connect(state_db) as db:
            db.execute("""CREATE TABLE tenant_oauth_states (
                state_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL,
                connection_id TEXT NOT NULL, provider_id TEXT NOT NULL,
                expires_at TEXT NOT NULL, consumed_at TEXT)""")
            db.execute("INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,NULL)",
                       ("1" * 64, *owner, "a" * 32, "ctrader_open_api", expiry.isoformat()))
        with sqlite3.connect(token_db) as db:
            db.execute("""CREATE TABLE tenant_oauth_tokens (
                tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, connection_id TEXT NOT NULL,
                provider_id TEXT NOT NULL, key_id TEXT NOT NULL, ciphertext_b64 TEXT NOT NULL,
                expires_at TEXT, scopes_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                revoked_at TEXT, PRIMARY KEY (tenant_id,subject_id,connection_id))""")
            db.execute("INSERT INTO tenant_oauth_tokens VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                       (*owner, "b" * 32, "ctrader_open_api", "kms-key-v1",
                        base64.b64encode(b"ciphertext-envelope").decode("ascii"),
                        expiry.isoformat(), json.dumps(["accounts"]), now.isoformat()))
        with sqlite3.connect(relay_db) as db:
            db.execute("""CREATE TABLE tenant_mt5_relay_tokens (
                token_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL,
                connection_id TEXT NOT NULL, source_id TEXT NOT NULL,
                created_at TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")
            db.execute("INSERT INTO tenant_mt5_relay_tokens VALUES (?,?,?,?,?,?,0)",
                       ("2" * 64, *owner, "c" * 32, "mt5_" + "d" * 32, now.isoformat()))

        archive = tmp_path / "provider-credentials.zip"
        export_provider_credential_vaults(
            oauth_state_db=state_db, oauth_token_db=token_db,
            mt5_relay_db=relay_db, output_archive=archive, signing_key=b"s" * 32,
            signing_key_id="test-sign-v1", now=now,
        )
        dry = import_provider_credential_archive(
            archive_path=archive, connection_factory=importer_factory, dry_run=True,
            verification_keys={"test-sign-v1": b"s" * 32},
            key_id_validator=lambda key_id: key_id == "kms-key-v1",
        )
        assert dry["status"] == "DRY_RUN_VALIDATED"
        assert dry["rows_inserted"] == {
            "oauth_states": 1, "oauth_tokens": 1, "mt5_relay_tokens": 1,
        }
        imported = import_provider_credential_archive(
            archive_path=archive, connection_factory=importer_factory, dry_run=False,
            verification_keys={"test-sign-v1": b"s" * 32},
            key_id_validator=lambda key_id: key_id == "kms-key-v1",
        )
        assert imported["status"] == "IMPORTED"
        repeated = import_provider_credential_archive(
            archive_path=archive, connection_factory=importer_factory, dry_run=False,
            verification_keys={"test-sign-v1": b"s" * 32},
            key_id_validator=lambda key_id: key_id == "kms-key-v1",
        )
        assert repeated["rows_inserted"] == {
            "oauth_states": 0, "oauth_tokens": 0, "mt5_relay_tokens": 0,
        }
        assert repeated["rows_already_identical"] == {
            "oauth_states": 1, "oauth_tokens": 1, "mt5_relay_tokens": 1,
        }
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for table in ("controlador_oauth_states", "controlador_oauth_tokens",
                          "controlador_mt5_relay_tokens"):
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                assert cur.fetchone()[0] == 1
            cur.execute("SELECT ciphertext FROM controlador_oauth_tokens")
            assert bytes(cur.fetchone()[0]) == b"ciphertext-envelope"

        # A later conflicting relay row must roll back earlier new state/token
        # inserts from the same archive transaction.
        with sqlite3.connect(relay_db) as db:
            db.execute("UPDATE tenant_mt5_relay_tokens SET source_id=? WHERE token_hash=?",
                       ("mt5_" + "f" * 32, "2" * 64))
        with sqlite3.connect(state_db) as db:
            db.execute("INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,NULL)",
                       ("3" * 64, "tenant-b", "subject-b", "e" * 32,
                        "ctrader_open_api", expiry.isoformat()))
        with sqlite3.connect(token_db) as db:
            db.execute("INSERT INTO tenant_oauth_tokens VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                       ("tenant-b", "subject-b", "f" * 32, "ctrader_open_api",
                        "kms-key-v1", base64.b64encode(b"new-envelope").decode("ascii"),
                        expiry.isoformat(), json.dumps(["accounts"]), now.isoformat()))
        conflict_archive = tmp_path / "conflicting-provider-credentials.zip"
        export_provider_credential_vaults(
            oauth_state_db=state_db, oauth_token_db=token_db,
            mt5_relay_db=relay_db, output_archive=conflict_archive,
            signing_key=b"s" * 32, signing_key_id="test-sign-v1", now=now,
        )
        with pytest.raises(RuntimeError, match="conflito de dados no cofre"):
            import_provider_credential_archive(
                archive_path=conflict_archive, connection_factory=importer_factory, dry_run=False,
                verification_keys={"test-sign-v1": b"s" * 32},
                key_id_validator=lambda key_id: key_id == "kms-key-v1",
            )
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for table in ("controlador_oauth_states", "controlador_oauth_tokens",
                          "controlador_mt5_relay_tokens"):
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                assert cur.fetchone()[0] == 1
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM {}").format(
                sql.Identifier(schema), sql.Identifier(importer_role)))
            cur.execute(sql.SQL("REVOKE ALL ON controlador_oauth_states, "
                                "controlador_oauth_tokens, controlador_mt5_relay_tokens FROM {}").format(
                sql.Identifier(importer_role)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(importer_role)))
        _cleanup(admin, schema, role, function_owner, worker_role)


def test_postgres_backup_restore_preserves_vault_data_rls_and_function_owner(tmp_path):
    if not shutil.which("pg_dump") or not shutil.which("pg_restore"):
        pytest.skip("PostgreSQL client utilities are not installed")
    admin, schema, role, function_owner, worker_role, factory, worker_factory = _fixture()
    dump_path = tmp_path / "credential-vaults.dump"
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("""INSERT INTO controlador_oauth_states
                (state_hash,tenant_id,subject_id,connection_id,provider_id,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s)""",
                ("a" * 64, "tenant-backup", "subject-backup", "a" * 32,
                 "ctrader_open_api", datetime.now(timezone.utc) + timedelta(minutes=5)))
            cur.execute("""INSERT INTO controlador_oauth_tokens
                (tenant_id,subject_id,connection_id,provider_id,key_id,ciphertext,scopes)
                VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                ("tenant-backup", "subject-backup", "b" * 32, "ctrader_open_api",
                 "kms-key-v1", b"encrypted-envelope", json.dumps(["accounts"])))
            cur.execute("""INSERT INTO controlador_mt5_relay_tokens
                (token_hash,tenant_id,subject_id,connection_id,source_id)
                VALUES (%s,%s,%s,%s,%s)""",
                ("c" * 64, "tenant-backup", "subject-backup", "c" * 32,
                 "mt5_" + "d" * 32))

        subprocess.run(
            ["pg_dump", "--format=custom", "--schema", schema,
             "--file", str(dump_path), DSN],
            check=True, capture_output=True, text=True,
        )
        assert dump_path.is_file() and dump_path.stat().st_size > 0

        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        subprocess.run(
            ["pg_restore", "--exit-on-error", "--dbname", DSN, str(dump_path)],
            check=True, capture_output=True, text=True,
        )
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            for table in ("controlador_oauth_states", "controlador_oauth_tokens",
                          "controlador_mt5_relay_tokens"):
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                assert cur.fetchone()[0] == 1
                cur.execute(
                    """SELECT c.relrowsecurity, c.relforcerowsecurity
                         FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname=%s AND c.relname=%s""", (schema, table))
                assert cur.fetchone() == (True, True)
            cur.execute("""
                SELECT count(DISTINCT pg_get_userbyid(p.proowner)),
                       bool_and(pg_get_userbyid(p.proowner) = %s)
                  FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                 WHERE n.nspname=%s AND p.proname IN (
                    'controlador_consume_oauth_state',
                    'controlador_resolve_mt5_relay_token',
                    'controlador_list_oauth_refresh_owners')
            """, (function_owner, schema))
            assert cur.fetchone() == (1, True)
    finally:
        _cleanup(admin, schema, role, function_owner, worker_role)


def test_deployment_role_grants_script_provisions_dedicated_function_owner(tmp_path):
    if not shutil.which("psql"):
        pytest.skip("psql client utility is not installed")
    migration = (Path(__file__).parent / "postgres_migrations"
                 / "0002_provider_credential_vaults.sql").read_text(encoding="utf-8")
    script = Path(__file__).parent / "postgres_migrations" / "0003_provider_credential_role_grants.psql"
    suffix = uuid.uuid4().hex[:12]
    schema = f"role_test_{suffix}"
    app_role = f"role_app_{suffix}"
    worker_role = f"role_worker_{suffix}"
    import_role = f"role_import_{suffix}"
    function_owner = f"role_fn_owner_{suffix}"
    password = uuid.uuid4().hex
    admin = psycopg.connect(DSN, autocommit=True)
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(app_role), sql.Literal(password)))
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(worker_role), sql.Literal(password)))
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(import_role), sql.Literal(password)))
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN BYPASSRLS").format(
                sql.Identifier(function_owner)))
            cur.execute(sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(schema)))
            cur.execute(migration)

        subprocess.run([
            "psql", DSN,
            "-v", f"schema_name={schema}",
            "-v", f"function_owner={function_owner}",
            "-v", f"app_role={app_role}",
            "-v", f"worker_role={worker_role}",
            "-v", f"import_role={import_role}",
            "-f", str(script),
        ], check=True, capture_output=True, text=True)

        with admin.cursor() as cur:
            cur.execute("SELECT rolcanlogin,rolbypassrls FROM pg_roles WHERE rolname=%s",
                        (function_owner,))
            assert cur.fetchone() == (False, True)
            for role_name in (app_role, worker_role, import_role):
                cur.execute("SELECT rolbypassrls FROM pg_roles WHERE rolname=%s", (role_name,))
                assert cur.fetchone() == (False,)
                cur.execute("SELECT pg_has_role(%s,%s,'MEMBER')", (role_name, function_owner))
                assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'SELECT')",
                        (app_role, f"{schema}.controlador_oauth_states"))
            assert cur.fetchone() == (True,)
            cur.execute("SELECT has_table_privilege(%s,%s,'INSERT')",
                        (import_role, f"{schema}.controlador_oauth_tokens"))
            assert cur.fetchone() == (True,)
            cur.execute("SELECT has_table_privilege(%s,%s,'SELECT')",
                        (worker_role, f"{schema}.controlador_oauth_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'INSERT')",
                        (worker_role, f"{schema}.controlador_oauth_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'UPDATE')",
                        (worker_role, f"{schema}.controlador_oauth_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'DELETE')",
                        (app_role, f"{schema}.controlador_oauth_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'DELETE')",
                        (app_role, f"{schema}.controlador_mt5_relay_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'DELETE')",
                        (worker_role, f"{schema}.controlador_oauth_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_table_privilege(%s,%s,'SELECT')",
                        (worker_role, f"{schema}.controlador_mt5_relay_tokens"))
            assert cur.fetchone() == (False,)
            cur.execute("SELECT has_function_privilege(%s,%s,'EXECUTE')",
                        (app_role, f"{schema}.controlador_consume_oauth_state(text)"))
            assert cur.fetchone() == (True,)
            cur.execute("SELECT has_function_privilege(%s,%s,'EXECUTE')",
                        (worker_role, f"{schema}.controlador_list_oauth_refresh_owners(integer)"))
            assert cur.fetchone() == (True,)
            cur.execute("SELECT has_function_privilege(%s,%s,'EXECUTE')",
                        (app_role, f"{schema}.controlador_list_oauth_refresh_owners(integer)"))
            assert cur.fetchone() == (False,)
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            for role_name in (app_role, worker_role, import_role, function_owner):
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))
        admin.close()
