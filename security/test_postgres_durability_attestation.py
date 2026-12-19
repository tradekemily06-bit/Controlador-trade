from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.postgres_durability_attestation import (
    PostgresDurabilityAttestationError,
    verify_postgres_durability_attestation,
)


def _signed_manifest(private_key, **overrides):
    now = datetime.now(timezone.utc)
    payload = {
        "schema_version": 4,
        "provider": "POSTGRESQL",
        "database_host": "db.example.test",
        "database_name": "controlador",
        "restore_target_database": "controlador_restore_drill_20261201",
        "restore_target_host": "restore.db.example.test",
        "restore_completed_at": (now - timedelta(minutes=2)).isoformat(),
        "source_system_identifier": "1001",
        "restore_system_identifier": "2002",
        "source_security_inventory_sha256": "c" * 64,
        "restored_security_inventory_sha256": "c" * 64,
        "pg_dump_verified": True,
        "pg_restore_verified": True,
        "integrity_verified": True,
        "offsite_verified": True,
        "immutable_retention_verified": True,
        "kms_encryption_verified": True,
        "isolated_restore_verified": True,
        "backup_sha256": "a" * 64,
        "offsite_object_ref": "s3://private-backups/controlador/postgres/backup.dump.ctbackup?versionId=version-1",
        "backup_size": 128,
        "kms_key_ref": "arn:aws:kms:sa-east-1:111122223333:key/example",
        "signing_key_ref": "arn:aws:kms:sa-east-1:111122223333:key/signing-key",
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(days=7)).isoformat(),
    }
    payload.update(overrides)
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    payload["signature"] = base64.b64encode(private_key.sign(canonical)).decode("ascii")
    return payload


def _public_key(private_key):
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(raw).decode("ascii")


def test_valid_signed_backup_and_restore_evidence_is_accepted(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    manifest = _signed_manifest(private_key)
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    report = verify_postgres_durability_attestation(
        path,
        _public_key(private_key),
        expected_host="db.example.test",
        expected_database="controlador",
        expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
    )

    assert report["verified"] is True
    assert report["production_durable_claim_trusted"] is True
    assert report["database_name"] == "controlador"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"pg_restore_verified": False}, "evidence is incomplete"),
        ({"database_name": "another_database"}, "another database"),
        ({"restore_target_database": "controlador"}, "separate database"),
        ({"restore_target_host": "db.example.test"}, "separate PostgreSQL host"),
        ({"expires_at": "2000-01-01T00:00:00+00:00"}, "expired"),
    ],
)
def test_incomplete_or_mismatched_evidence_is_rejected(tmp_path, overrides, message):
    private_key = Ed25519PrivateKey.generate()
    manifest = _signed_manifest(private_key, **overrides)
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(PostgresDurabilityAttestationError, match=message):
        verify_postgres_durability_attestation(
            path,
            _public_key(private_key),
            expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
        )


@pytest.mark.parametrize("verification_clock", [datetime(2026, 12, 17, 12, 0), "not-a-datetime"])
def test_verifier_rejects_naive_or_invalid_verification_clock(tmp_path, verification_clock):
    private_key = Ed25519PrivateKey.generate()
    manifest = _signed_manifest(private_key)
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(PostgresDurabilityAttestationError, match="verification clock must be timezone-aware"):
        verify_postgres_durability_attestation(
            path,
            _public_key(private_key),
            expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
            now=verification_clock,
        )


def test_verifier_rejects_manifest_larger_than_size_limit(tmp_path):
    path = tmp_path / "oversized-durability.json"
    path.write_bytes(b" " * (64 * 1024 + 1))

    with pytest.raises(PostgresDurabilityAttestationError, match="file size is invalid"):
        verify_postgres_durability_attestation(
            path,
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
        )


def test_tampered_manifest_signature_is_rejected(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    manifest = _signed_manifest(private_key)
    manifest["offsite_object_ref"] = "s3://attacker/replaced.dump"
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(PostgresDurabilityAttestationError, match="signature is invalid"):
        verify_postgres_durability_attestation(
            path,
            _public_key(private_key),
            expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
        )


def test_verifier_rejects_manifest_signed_by_unexpected_key_identity(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    manifest = _signed_manifest(private_key)
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PostgresDurabilityAttestationError, match="trusted key"):
        verify_postgres_durability_attestation(
            path, _public_key(private_key), expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/another-key",
        )


def test_environment_factory_does_not_claim_durability_without_signed_evidence(monkeypatch):
    from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory

    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://app:secret@db.example.test/controlador?sslmode=verify-full",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    monkeypatch.delenv("CONTROLADOR_POSTGRES_DURABILITY_ATTESTATION_FILE", raising=False)
    monkeypatch.delenv("CONTROLADOR_POSTGRES_DURABILITY_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("CONTROLADOR_POSTGRES_DURABILITY_SIGNING_KEY_ARN", raising=False)

    factory = EnvironmentPostgresConnectionFactory.from_environment()

    assert factory.shared_database is True
    assert factory.production_durable is False
    assert factory.durability_attestation is None


def test_environment_factory_accepts_only_matching_signed_evidence(tmp_path, monkeypatch):
    from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory

    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(_signed_manifest(private_key)), encoding="utf-8")
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://app:secret@db.example.test/controlador?sslmode=verify-full",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_ATTESTATION_FILE", str(path))
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DURABILITY_PUBLIC_KEY",
        _public_key(private_key),
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_SIGNING_KEY_ARN", "arn:aws:kms:sa-east-1:111122223333:key/signing-key")

    factory = EnvironmentPostgresConnectionFactory.from_environment()

    assert factory.production_durable is True
    assert factory.durability_attestation["verified"] is True


def test_environment_factory_keeps_durability_false_for_invalid_evidence(tmp_path, monkeypatch):
    from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory

    private_key = Ed25519PrivateKey.generate()
    manifest = _signed_manifest(private_key, database_name="different")
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://app:secret@db.example.test/controlador?sslmode=verify-full",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_ATTESTATION_FILE", str(path))
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DURABILITY_PUBLIC_KEY",
        _public_key(private_key),
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_SIGNING_KEY_ARN", "arn:aws:kms:sa-east-1:111122223333:key/signing-key")

    factory = EnvironmentPostgresConnectionFactory.from_environment()

    assert factory.production_durable is False
    assert factory.durability_attestation is None
    assert factory.durability_attestation_error == "PostgresDurabilityAttestationError"

def test_environment_factory_rechecks_expiration_after_startup(tmp_path, monkeypatch):
    from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory

    private_key = Ed25519PrivateKey.generate()
    issued = datetime.now(timezone.utc)
    manifest = _signed_manifest(
        private_key,
        issued_at=issued.isoformat(),
        expires_at=(issued + timedelta(days=1)).isoformat(),
    )
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://app:secret@db.example.test/controlador?sslmode=verify-full",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_ATTESTATION_FILE", str(path))
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DURABILITY_PUBLIC_KEY",
        _public_key(private_key),
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_SIGNING_KEY_ARN", "arn:aws:kms:sa-east-1:111122223333:key/signing-key")

    factory = EnvironmentPostgresConnectionFactory.from_environment()
    assert factory.production_durable is True

    expired = _signed_manifest(
        private_key,
        issued_at=(issued - timedelta(days=2)).isoformat(),
        restore_completed_at=(issued - timedelta(days=2, minutes=5)).isoformat(),
        expires_at=(issued - timedelta(days=1)).isoformat(),
    )
    path.write_text(json.dumps(expired), encoding="utf-8")
    assert factory.production_durable is False
    assert factory.durability_attestation is None

def test_verifier_bounds_read_if_manifest_grows_after_stat(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    path = tmp_path / "growing-durability.json"
    path.write_bytes(b" " * (64 * 1024 + 1))

    original_stat = Path.stat
    stat_calls = 0

    def report_small_size_after_file_check(self, *args, **kwargs):
        nonlocal stat_calls
        result = original_stat(self, *args, **kwargs)
        if self == path:
            stat_calls += 1
            # Path.is_file() performs the first stat. Make the explicit
            # pre-read size check observe a small file, simulating growth
            # between the metadata check and the bounded read.
            if stat_calls >= 2:
                fields = list(result)
                fields[6] = 1
                return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", report_small_size_after_file_check)

    with pytest.raises(PostgresDurabilityAttestationError, match="file size is invalid"):
        verify_postgres_durability_attestation(
            path,
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
        )

    assert stat_calls >= 2


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source_system_identifier": "2002"}, "belongs to the source PostgreSQL cluster"),
        ({"source_security_inventory_sha256": "d" * 64}, "differs from source"),
        ({"restored_security_inventory_sha256": "not-a-digest"}, "evidence is missing or invalid"),
    ],
)
def test_durability_verifier_requires_distinct_clusters_and_matching_security_digest(
    tmp_path, overrides, message
):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(
        json.dumps(_signed_manifest(private_key, **overrides)), encoding="utf-8"
    )
    with pytest.raises(PostgresDurabilityAttestationError, match=message):
        verify_postgres_durability_attestation(
            path,
            _public_key(private_key),
            expected_host="db.example.test",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:sa-east-1:111122223333:key/signing-key",
        )

@pytest.mark.parametrize(("cluster_value", "expected"), [("123456789", "123456789"), (None, None)])
def test_connection_factory_reads_live_cluster_identity_fail_closed(
    monkeypatch, cluster_value, expected
):
    from security.postgres_connection_factory import (
        EnvironmentPostgresConnectionFactory,
        PostgresConnectionConfigurationError,
    )

    class Cursor:
        def __init__(self):
            self.query = None
        def execute(self, query):
            self.query = query
        def fetchone(self):
            return (cluster_value,)
        def close(self):
            pass

    class Connection:
        def __init__(self):
            self.cursor_value = Cursor()
            self.closed = False
        def cursor(self):
            return self.cursor_value
        def close(self):
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(
        EnvironmentPostgresConnectionFactory,
        "__call__",
        lambda self: connection,
    )
    factory = EnvironmentPostgresConnectionFactory(
        "postgresql://app:secret@db.example.test/controlador?sslmode=verify-full",
        shared_database=True,
    )
    if expected is None:
        with pytest.raises(PostgresConnectionConfigurationError, match="cluster system identifier"):
            factory.get_database_system_identifier()
    else:
        assert factory.get_database_system_identifier() == expected
        assert "pg_control_system" in connection.cursor_value.query
    assert connection.closed
