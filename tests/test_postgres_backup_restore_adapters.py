from __future__ import annotations

import base64
import io
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from security.postgres_backup_restore_adapters import (
    KMSManifestSigner,
    S3ObjectLockImmutableStoreAdapter,
    SubprocessPostgreSQLDumpAdapter,
    SubprocessPostgreSQLRestoreAdapter,
)
from security.postgres_backup_restore_orchestrator import (
    BackupArtifact,
    BackupRestoreOrchestrationError,
    DatabaseIdentity,
)


class FakeS3:
    def __init__(self, payload: bytes, retain_until: datetime):
        self.payload = payload
        self.retain_until = retain_until
        self.put = None
        self.version_calls = []

    def put_object(self, **kwargs):
        self.put = kwargs
        return {"VersionId": "version-123"}

    def head_object(self, **kwargs):
        self.version_calls.append(("head", kwargs))
        return {
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": self.retain_until,
            "SSEKMSKeyId": "arn:aws:kms:us-east-1:123456789012:key/backup",
            "ServerSideEncryption": "aws:kms",
            "Metadata": {"sha256": __import__("hashlib").sha256(self.payload).hexdigest()},
        }

    def get_object(self, **kwargs):
        self.version_calls.append(("get", kwargs))
        return {"Body": io.BytesIO(self.payload)}


def _secure_passfile(tmp_path):
    path = tmp_path / "pgpass"
    path.write_text("db.internal:5432:*:restricted:test-secret\\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def test_pg_dump_uses_custom_format_and_does_not_put_password_in_arguments(tmp_path):
    destination = tmp_path / "backup.dump"
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        Path(command[command.index("--file") + 1]).write_bytes(b"dump bytes")
        return SimpleNamespace(returncode=0)

    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {"PGPASSFILE": str(_secure_passfile(tmp_path)), "PGUSER": "restricted"},
        runner=runner,
    )
    adapter.dump(DatabaseIdentity("db.internal", "controller"), destination)

    command, kwargs = calls[0]
    assert "--format=custom" in command
    assert "--no-owner" in command and "--no-acl" in command
    assert "secret" not in " ".join(command)
    assert kwargs["env"]["PGPASSFILE"].endswith("pgpass")
    assert destination.read_bytes() == b"dump bytes"


def test_s3_adapter_reads_back_exact_version_and_checks_compliance_and_kms(tmp_path):
    payload = b"verified postgres backup"
    digest = __import__("hashlib").sha256(payload).hexdigest()
    retain_until = datetime(2027, 1, 10, tzinfo=timezone.utc)
    s3 = FakeS3(payload, retain_until)
    artifact_path = tmp_path / "backup.dump"
    artifact_path.write_bytes(payload)
    adapter = S3ObjectLockImmutableStoreAdapter(
        s3,
        bucket="offsite-backups",
        key_prefix="controlador/postgres",
        region="us-east-1",
        expected_bucket_owner="123456789012",
        offsite_verifier=lambda bucket, region, owner: (
            bucket == "offsite-backups" and region == "us-east-1" and owner == "123456789012"
        ),
    )

    evidence = adapter.upload_and_verify(
        BackupArtifact(artifact_path, len(payload), digest),
        kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/backup",
        retain_until=retain_until,
    )

    assert evidence.object_ref.endswith("versionId=version-123")
    assert evidence.backup_sha256 == digest
    assert evidence.offsite_verified is True
    assert evidence.immutable_retention_verified is True
    assert evidence.kms_encryption_verified is True
    assert s3.put["ObjectLockMode"] == "COMPLIANCE"
    assert s3.put["ServerSideEncryption"] == "aws:kms"
    assert all(call[1]["VersionId"] == "version-123" for call in s3.version_calls)


def test_s3_adapter_rejects_missing_offsite_proof(tmp_path):
    payload = b"backup"
    digest = __import__("hashlib").sha256(payload).hexdigest()
    retain_until = datetime(2027, 1, 10, tzinfo=timezone.utc)
    s3 = FakeS3(payload, retain_until)
    path = tmp_path / "backup.dump"
    path.write_bytes(payload)
    adapter = S3ObjectLockImmutableStoreAdapter(
        s3, bucket="bucket", key_prefix="backup", region="us-east-1",
        offsite_verifier=lambda *_: False,
    )
    evidence = adapter.upload_and_verify(
        BackupArtifact(path, len(payload), digest),
        kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/backup",
        retain_until=retain_until,
    )
    assert evidence.offsite_verified is False


def test_pg_restore_downloads_exact_version_and_checks_target(tmp_path):
    payload = b"custom format dump"
    digest = __import__("hashlib").sha256(payload).hexdigest()
    s3 = FakeS3(payload, datetime(2027, 1, 10, tzinfo=timezone.utc))
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    target = DatabaseIdentity("isolated.internal", "controller_restore")
    adapter = SubprocessPostgreSQLRestoreAdapter(
        s3,
        lambda identity: {"PGPASSFILE": str(_secure_passfile(tmp_path))},
        integrity_checker=lambda identity, env: identity == target and env["PGPASSFILE"].endswith("pgpass"),
        schema_version_reader=lambda identity, env: "25",
        runner=runner,
        clock=lambda: datetime(2026, 12, 3, 12, tzinfo=timezone.utc),
    )
    evidence = adapter.restore_and_verify(
        "s3://offsite-backups/controlador/backup.dump?versionId=version-123",
        target,
        digest,
    )
    command, kwargs = calls[0]
    assert "--exit-on-error" in command
    assert "--no-owner" in command and "--no-acl" in command
    assert "restore-secret" not in " ".join(command)
    assert kwargs["env"]["PGPASSFILE"].endswith("pgpass")
    assert evidence.pg_restore_verified is True
    assert evidence.integrity_verified is True
    assert evidence.isolated_restore_verified is True
    assert evidence.schema_version == "25"


def test_pg_restore_rejects_unversioned_object_before_downloading():
    s3 = FakeS3(b"dump", datetime(2027, 1, 10, tzinfo=timezone.utc))
    adapter = SubprocessPostgreSQLRestoreAdapter(
        s3, lambda _: {},
        integrity_checker=lambda *_: True,
        schema_version_reader=lambda *_: "25",
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="exact versioned"):
        adapter.restore_and_verify(
            "s3://bucket/key", DatabaseIdentity("isolated", "restore"), "a" * 64
        )
    assert s3.version_calls == []


def test_kms_manifest_signer_uses_ed25519_without_exporting_private_key():
    class FakeKMS:
        def __init__(self):
            self.request = None

        def sign(self, **kwargs):
            self.request = kwargs
            return {"Signature": b"signed-by-kms"}

    kms = FakeKMS()
    signature = KMSManifestSigner(
        kms, key_arn="arn:aws:kms:us-east-1:123456789012:key/signing"
    ).sign_ed25519(b"canonical manifest")
    assert base64.b64decode(signature) == b"signed-by-kms"
    assert kms.request["SigningAlgorithm"] == "EDDSA"
    assert kms.request["MessageType"] == "RAW"
    assert kms.request["Message"] == b"canonical manifest"


def test_database_environment_rejects_inline_pgpassword(tmp_path):
    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {"PGPASSWORD": "must-not-be-in-process-environment"}
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="PGPASSWORD is forbidden"):
        adapter.dump(DatabaseIdentity("db.internal", "controller"), tmp_path / "backup.dump")
