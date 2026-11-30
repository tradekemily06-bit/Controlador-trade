from __future__ import annotations

import base64
import json
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from security.provider_credential_migration import (
    export_provider_credential_vaults,
    import_provider_credential_archive,
)


def _db(path, schema, inserts):
    with sqlite3.connect(path) as db:
        db.executescript(schema)
        for sql, params in inserts:
            db.execute(sql, params)


def _sources(tmp_path):
    now = datetime.now(timezone.utc)
    active = (now + timedelta(minutes=5)).isoformat()
    expired = (now - timedelta(minutes=5)).isoformat()
    state_db = tmp_path / "states.sqlite3"
    token_db = tmp_path / "tokens.sqlite3"
    relay_db = tmp_path / "relay.sqlite3"
    owner = ("tenant-a", "subject-a")
    _db(
        state_db,
        """CREATE TABLE tenant_oauth_states (
             state_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL,
             connection_id TEXT NOT NULL, provider_id TEXT NOT NULL,
             expires_at TEXT NOT NULL, consumed_at TEXT
           );""",
        [
            ("INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,?)",
             ("a" * 64, *owner, "1" * 32, "ctrader_open_api", active, None)),
            ("INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,?)",
             ("b" * 64, *owner, "1" * 32, "ctrader_open_api", expired, None)),
            ("INSERT INTO tenant_oauth_states VALUES (?,?,?,?,?,?,?)",
             ("c" * 64, *owner, "1" * 32, "ctrader_open_api", active, now.isoformat())),
        ],
    )
    ciphertext = base64.b64encode(b"ciphertext-only-envelope").decode("ascii")
    _db(
        token_db,
        """CREATE TABLE tenant_oauth_tokens (
             tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, connection_id TEXT NOT NULL,
             provider_id TEXT NOT NULL, key_id TEXT NOT NULL, ciphertext_b64 TEXT NOT NULL,
             expires_at TEXT, scopes_json TEXT NOT NULL, updated_at TEXT NOT NULL,
             revoked_at TEXT, PRIMARY KEY (tenant_id,subject_id,connection_id)
           );""",
        [("INSERT INTO tenant_oauth_tokens VALUES (?,?,?,?,?,?,?,?,?,?)",
          (*owner, "2" * 32, "ctrader_open_api", "kms-key-v1", ciphertext,
           active, json.dumps(["accounts"]), now.isoformat(), None))],
    )
    _db(
        relay_db,
        """CREATE TABLE tenant_mt5_relay_tokens (
             token_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL,
             connection_id TEXT NOT NULL, source_id TEXT NOT NULL,
             created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revoked INTEGER NOT NULL DEFAULT 0
           );""",
        [("INSERT INTO tenant_mt5_relay_tokens "
          "(token_hash,tenant_id,subject_id,connection_id,source_id,created_at,revoked) "
          "VALUES (?,?,?,?,?,?,?)",
          ("d" * 64, *owner, "3" * 32, "mt5_" + "e" * 32,
           now.strftime("%Y-%m-%d %H:%M:%S"), 1))],
    )
    return state_db, token_db, relay_db


def test_export_is_digest_and_ciphertext_only_and_records_snapshot_hashes(tmp_path):
    sources = _sources(tmp_path)
    archive_path = tmp_path / "credential-export.zip"
    result = export_provider_credential_vaults(
        oauth_state_db=sources[0], oauth_token_db=sources[1],
        mt5_relay_db=sources[2], output_archive=archive_path,
            signing_key=b"s" * 32, signing_key_id="test-sign-v1",
    )

    assert result["plaintext_credentials_exported"] is False
    assert result["table_row_counts"] == {
        "oauth_states": 1, "oauth_tokens": 1, "mt5_relay_tokens": 1,
    }
    assert result["skipped"] == {
        "oauth_states_consumed": 1, "oauth_states_expired": 1,
    }
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        records_bytes = archive.read("records.json")
    records = json.loads(records_bytes)
    assert set(manifest["source_snapshots"]) == {
        "oauth_states", "oauth_tokens", "mt5_relay_tokens",
    }
    assert all(len(v["snapshot_sha256"]) == 64 for v in manifest["source_snapshots"].values())
    assert b"raw-access-token" not in records_bytes
    assert b"raw-refresh-token" not in records_bytes
    assert b"ciphertext-only-envelope" not in records_bytes
    token = next(row for row in records if row["table"] == "oauth_tokens")
    assert base64.b64decode(token["ciphertext_b64"]) == b"ciphertext-only-envelope"
    relay = next(row for row in records if row["table"] == "mt5_relay_tokens")
    assert relay["revoked_at"] is not None


def test_export_refuses_to_overwrite_existing_archive_and_symlinked_sources(tmp_path):
    sources = _sources(tmp_path)
    archive_path = tmp_path / "already-there.zip"
    archive_path.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        export_provider_credential_vaults(
            oauth_state_db=sources[0], oauth_token_db=sources[1],
            mt5_relay_db=sources[2], output_archive=archive_path,
            signing_key=b"s" * 32, signing_key_id="test-sign-v1",
        )
    archive_path.unlink()
    linked = tmp_path / "linked.sqlite3"
    linked.symlink_to(sources[0])
    with pytest.raises(ValueError, match="link simbólico"):
        export_provider_credential_vaults(
            oauth_state_db=linked, oauth_token_db=sources[1],
            mt5_relay_db=sources[2], output_archive=archive_path,
            signing_key=b"s" * 32, signing_key_id="test-sign-v1",
        )


def test_import_rejects_modified_archive_before_opening_database(tmp_path):
    sources = _sources(tmp_path)
    archive_path = tmp_path / "credential-export.zip"
    export_provider_credential_vaults(
        oauth_state_db=sources[0], oauth_token_db=sources[1],
        mt5_relay_db=sources[2], output_archive=archive_path,
            signing_key=b"s" * 32, signing_key_id="test-sign-v1",
    )
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(archive_path) as original, zipfile.ZipFile(tampered, "w") as changed:
        changed.writestr("manifest.json", original.read("manifest.json"))
        changed.writestr("records.json", original.read("records.json") + b" ")
    with pytest.raises(ValueError, match="assinatura"):
        import_provider_credential_archive(
            archive_path=tampered,
            connection_factory=lambda: pytest.fail("database must not be opened"),
            verification_keys={"test-sign-v1": b"s" * 32},
        )


def test_effective_import_requires_kms_key_version_validation(tmp_path):
    sources = _sources(tmp_path)
    archive_path = tmp_path / "credential-export.zip"
    export_provider_credential_vaults(
        oauth_state_db=sources[0], oauth_token_db=sources[1],
        mt5_relay_db=sources[2], output_archive=archive_path,
            signing_key=b"s" * 32, signing_key_id="test-sign-v1",
    )
    with pytest.raises(RuntimeError, match="validação KMS"):
        import_provider_credential_archive(
            archive_path=archive_path, connection_factory=lambda: None, dry_run=False,
            verification_keys={"test-sign-v1": b"s" * 32},
        )
