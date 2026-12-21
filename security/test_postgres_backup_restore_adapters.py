from __future__ import annotations

import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import security.postgres_backup_restore_adapters as backup_adapters

from security.postgres_backup_restore_adapters import (
    AWSKMSManifestSigner,
    S3ObjectLockKMSAdapter,
    S3IsolatedPostgreSQLRestoreAdapter,
    SubprocessPostgreSQLDumpAdapter,
)
from security.postgres_backup_restore_orchestrator import (
    BackupArtifact,
    BackupRestoreOrchestrationError,
    DatabaseIdentity,
)


class FakeS3:
    def __init__(self, payload: bytes, *, version: str = "v-123", lock_mode: str = "COMPLIANCE"):
        self.payload = payload
        self.version = version
        self.lock_mode = lock_mode
        self.put = None

    def head_bucket(self, **kwargs):
        return {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-west-2"}}}

    def get_bucket_versioning(self, **kwargs):
        return {"Status": "Enabled"}

    def get_object_lock_configuration(self, **kwargs):
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}

    def put_object(self, **kwargs):
        self.put = kwargs
        return {"VersionId": self.version}

    def head_object(self, **kwargs):
        return {
            "VersionId": kwargs["VersionId"],
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": self.put["SSEKMSKeyId"],
            "ObjectLockMode": self.lock_mode,
            "ObjectLockRetainUntilDate": self.put["ObjectLockRetainUntilDate"],
            "Metadata": {"sha256": self.put["Metadata"]["sha256"]},
            "ContentLength": len(self.payload),
        }

    def get_object(self, **kwargs):
        assert kwargs["VersionId"] == self.version
        return {"Body": io.BytesIO(self.payload)}


def test_s3_adapter_verifies_exact_version_content_lock_and_kms(tmp_path):
    payload = b"realistic custom format dump"
    path = tmp_path / "backup.dump"
    path.write_bytes(payload)
    artifact = BackupArtifact(path, len(payload), __import__("hashlib").sha256(payload).hexdigest())
    client = FakeS3(payload)
    retain_until = datetime.now(timezone.utc) + timedelta(days=35)

    evidence = S3ObjectLockKMSAdapter(
        client, bucket="private-backups", key_prefix="controlador/postgres", source_region="us-east-1"
    ).upload_and_verify(
        artifact,
        kms_key_ref="arn:aws:kms:us-west-2:123456789012:key/encryption",
        retain_until=retain_until,
    )

    assert evidence.object_ref.endswith("?versionId=v-123")
    assert evidence.object_lock_mode == "COMPLIANCE"
    assert evidence.backup_sha256 == artifact.sha256
    assert client.put["IfNoneMatch"] == "*"
    assert client.put["ServerSideEncryption"] == "aws:kms"
    assert client.put["ObjectLockMode"] == "COMPLIANCE"


def test_s3_adapter_rejects_non_compliance_lock(tmp_path):
    payload = b"dump"
    path = tmp_path / "backup.dump"
    path.write_bytes(payload)
    artifact = BackupArtifact(path, len(payload), __import__("hashlib").sha256(payload).hexdigest())
    client = FakeS3(payload, lock_mode="GOVERNANCE")

    with pytest.raises(BackupRestoreOrchestrationError, match="metadata read-back"):
        S3ObjectLockKMSAdapter(client, bucket="private-backups", key_prefix="db", source_region="us-east-1").upload_and_verify(
            artifact,
            kms_key_ref="arn:aws:kms:us-west-2:123456789012:key/encryption",
            retain_until=datetime.now(timezone.utc) + timedelta(days=35),
        )


def test_s3_adapter_rejects_bucket_without_versioning(tmp_path):
    class NoVersioning(FakeS3):
        def get_bucket_versioning(self, **kwargs):
            return {"Status": "Suspended"}

    path = tmp_path / "backup.dump"
    path.write_bytes(b"dump")
    artifact = BackupArtifact(path, 4, __import__("hashlib").sha256(b"dump").hexdigest())
    with pytest.raises(BackupRestoreOrchestrationError, match="versioning"):
        S3ObjectLockKMSAdapter(NoVersioning(b"dump"), bucket="private-backups", key_prefix="db", source_region="us-east-1").upload_and_verify(
            artifact,
            kms_key_ref="arn:aws:kms:us-west-2:123456789012:key/encryption",
            retain_until=datetime.now(timezone.utc) + timedelta(days=35),
        )


def test_kms_signer_uses_raw_ed25519_and_returns_base64_signature():
    class KMS:
        def sign(self, **kwargs):
            assert kwargs["MessageType"] == "RAW"
            assert kwargs["SigningAlgorithm"] == "ED25519_SHA_512"
            assert kwargs["Message"] == b"canonical"
            return {"Signature": b"s" * 64}

    signer = AWSKMSManifestSigner(
        KMS(), key_arn="arn:aws:kms:us-east-1:123456789012:key/signing"
    )
    import base64
    assert base64.b64decode(signer.sign_ed25519(b"canonical")) == b"s" * 64


def test_pg_dump_uses_verified_tls_and_injected_passfile(tmp_path):
    passfile = tmp_path / "pgpass"
    passfile.write_text("db.internal:5432:controlador:backup:secret\n", encoding="utf-8")
    if os.name != "nt":
        passfile.chmod(0o600)
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    destination = tmp_path / "dump.custom"
    seen = {}

    def runner(args, **kwargs):
        seen["args"] = args
        seen["env"] = kwargs["env"]
        Path(args[args.index("--file") + 1]).write_bytes(b"custom dump")
        return SimpleNamespace(returncode=0)

    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
        },
        runner=runner,
        passfile_acl_verifier=lambda path: True,
    )
    adapter.dump(DatabaseIdentity("db.internal", "controlador"), destination)

    assert destination.read_bytes() == b"custom dump"
    assert "--format=custom" in seen["args"]
    assert "--no-owner" in seen["args"]
    assert "PGPASSFILE" in seen["env"]


def test_pg_dump_rejects_unverified_tls_before_running(tmp_path):
    passfile = tmp_path / "pgpass"
    passfile.write_text("secret", encoding="utf-8")
    if os.name != "nt":
        passfile.chmod(0o600)
    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "require",
            "PGPASSFILE": str(passfile),
        },
        runner=lambda *args, **kwargs: pytest.fail("command must not run"),
        passfile_acl_verifier=lambda path: True,
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="verify-full"):
        adapter.dump(DatabaseIdentity("db.internal", "controlador"), tmp_path / "dump")


def test_s3_adapter_rejects_same_region_bucket(tmp_path):
    class SameRegion(FakeS3):
        def head_bucket(self, **kwargs):
            return {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": "us-east-1"}}}

    payload = b"dump"
    path = tmp_path / "backup.dump"
    path.write_bytes(payload)
    artifact = BackupArtifact(path, len(payload), __import__("hashlib").sha256(payload).hexdigest())
    with pytest.raises(BackupRestoreOrchestrationError, match="different region"):
        S3ObjectLockKMSAdapter(
            SameRegion(payload), bucket="private-backups", key_prefix="db", source_region="us-east-1"
        ).upload_and_verify(
            artifact,
            kms_key_ref="arn:aws:kms:us-west-2:123456789012:key/encryption",
            retain_until=datetime.now(timezone.utc) + timedelta(days=35),
        )


def test_pg_dump_rejects_password_environment_and_requires_passfile(tmp_path):
    passfile = tmp_path / "pgpass"
    passfile.write_text("db.internal:5432:controlador:backup:secret\n", encoding="utf-8")
    if os.name != "nt":
        passfile.chmod(0o600)
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
            "PGPASSWORD": "must-not-be-used",
        },
        runner=lambda *args, **kwargs: pytest.fail("command must not run"),
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="PGPASSFILE"):
        adapter.dump(DatabaseIdentity("db.internal", "controlador"), tmp_path / "dump")


def test_restore_adapter_downloads_exact_version_and_verifies_restored_database(tmp_path, monkeypatch):
    import hashlib
    import sys

    payload = b"custom format backup bytes"
    digest = hashlib.sha256(payload).hexdigest()
    s3 = FakeS3(payload)
    passfile = tmp_path / "pgpass"
    passfile.write_text("restore.internal:5432:controlador_restore:restore:secret\n", encoding="utf-8")
    if os.name != "nt":
        passfile.chmod(0o600)
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    seen = {}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query):
            seen["health_query"] = query
            return SimpleNamespace(fetchone=lambda: (1,))

    def connect(**kwargs):
        seen["connect_kwargs"] = kwargs
        return Connection()

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))

    def runner(args, **kwargs):
        seen["restore_args"] = args
        seen["restore_env"] = kwargs["env"]
        return SimpleNamespace(returncode=0)

    adapter = S3IsolatedPostgreSQLRestoreAdapter(
        s3,
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGUSER": "restore_user",
            "PGPORT": "5432",
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
        },
        integrity_verifier=lambda connection, expected: expected == digest,
        schema_version_provider=lambda connection: "26",
        database_evidence_provider=lambda identity: {
            "system_identifier": "1001" if identity.host == "source.internal" else "2002",
            "security_inventory_sha256": "c" * 64,
        },
        runner=runner,
        clock=lambda: datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
        passfile_acl_verifier=lambda path: True,
    )
    target = DatabaseIdentity("restore.internal", "controlador_restore")
    source = DatabaseIdentity("source.internal", "controlador")
    source_evidence = adapter.capture_source_evidence(source)

    evidence = adapter.restore_and_verify(
        "s3://private-backups/controlador/db.dump?versionId=v-123",
        target,
        digest,
        source_evidence=source_evidence,
    )

    assert evidence.target == target
    assert evidence.pg_restore_verified is True
    assert evidence.integrity_verified is True
    assert evidence.isolated_restore_verified is True
    assert evidence.schema_version == "26"
    assert "--exit-on-error" in seen["restore_args"]
    assert "--single-transaction" in seen["restore_args"]
    assert seen["connect_kwargs"]["host"] == "restore.internal"
    assert seen["connect_kwargs"]["passfile"] == str(passfile)
    assert seen["connect_kwargs"]["sslmode"] == "verify-full"


def test_restore_adapter_rejects_checksum_mismatch_before_pg_restore(tmp_path):
    payload = b"backup bytes"
    s3 = FakeS3(payload)
    passfile = tmp_path / "pgpass"
    passfile.write_text("restore.internal:5432:controlador_restore:restore:secret\n", encoding="utf-8")
    if os.name != "nt":
        passfile.chmod(0o600)
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    adapter = S3IsolatedPostgreSQLRestoreAdapter(
        s3,
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
        },
        integrity_verifier=lambda connection, expected: True,
        schema_version_provider=lambda connection: "26",
        database_evidence_provider=lambda identity: {
            "system_identifier": "1001" if identity.host == "source.internal" else "2002",
            "security_inventory_sha256": "c" * 64,
        },
        runner=lambda *args, **kwargs: pytest.fail("pg_restore must not run after a checksum mismatch"),
        passfile_acl_verifier=lambda path: True,
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="checksum"):
        adapter.restore_and_verify(
            "s3://private-backups/controlador/db.dump?versionId=v-123",
            DatabaseIdentity("restore.internal", "controlador_restore"),
            "0" * 64,
            source_evidence=adapter.capture_source_evidence(
                DatabaseIdentity("source.internal", "controlador")
            ),
        )


def test_pg_dump_rejects_unrecognized_environment_values(tmp_path):
    passfile = tmp_path / "pgpass"
    passfile.write_text("db.internal:5432:controlador:backup:secret\n", encoding="utf-8")
    if os.name != "nt":
        passfile.chmod(0o600)
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
            "AWS_SECRET_ACCESS_KEY": "must-not-be-forwarded",
        },
        runner=lambda *args, **kwargs: pytest.fail("command must not run"),
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="unsupported environment keys"):
        adapter.dump(DatabaseIdentity("db.internal", "controlador"), tmp_path / "dump")


def test_s3_adapter_fails_closed_without_region_header(tmp_path):
    class MissingRegion(FakeS3):
        def head_bucket(self, **kwargs):
            return {"ResponseMetadata": {"HTTPHeaders": {}}}

    payload = b"dump"
    path = tmp_path / "backup.dump"
    path.write_bytes(payload)
    artifact = BackupArtifact(path, len(payload), __import__("hashlib").sha256(payload).hexdigest())
    with pytest.raises(BackupRestoreOrchestrationError, match="did not return the bucket region"):
        S3ObjectLockKMSAdapter(
            MissingRegion(payload), bucket="private-backups", key_prefix="db", source_region="us-east-1"
        ).upload_and_verify(
            artifact,
            kms_key_ref="arn:aws:kms:us-west-2:123456789012:key/encryption",
            retain_until=datetime.now(timezone.utc) + timedelta(days=35),
        )


def test_s3_adapter_rejects_encryption_key_in_different_region(tmp_path):
    payload = b"dump"
    path = tmp_path / "backup.dump"
    path.write_bytes(payload)
    artifact = BackupArtifact(path, len(payload), __import__("hashlib").sha256(payload).hexdigest())
    client = FakeS3(payload)
    with pytest.raises(BackupRestoreOrchestrationError, match="same region"):
        S3ObjectLockKMSAdapter(
            client, bucket="private-backups", key_prefix="db", source_region="us-east-1"
        ).upload_and_verify(
            artifact,
            kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/encryption",
            retain_until=datetime.now(timezone.utc) + timedelta(days=35),
        )


def test_windows_pgpass_requires_host_acl_verifier(tmp_path, monkeypatch):
    passfile = tmp_path / "pgpass"
    passfile.write_text("db.internal:5432:controlador:backup:secret\\n", encoding="utf-8")
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    monkeypatch.setattr(backup_adapters, "_is_windows", lambda: True)
    adapter = SubprocessPostgreSQLDumpAdapter(
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
        },
        runner=lambda *args, **kwargs: pytest.fail("pg_dump must not run without ACL proof"),
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="host-provided restrictive ACL verifier"):
        adapter.dump(DatabaseIdentity("db.internal", "controlador"), tmp_path / "dump")


def test_windows_pgpass_rejects_broad_acl_and_accepts_verified_acl(tmp_path, monkeypatch):
    passfile = tmp_path / "pgpass"
    passfile.write_text("db.internal:5432:controlador:backup:secret\\n", encoding="utf-8")
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    monkeypatch.setattr(backup_adapters, "_is_windows", lambda: True)
    resolver = lambda identity: {
        "PGHOST": identity.host,
        "PGDATABASE": identity.database,
        "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": str(cert),
        "PGPASSFILE": str(passfile),
    }
    rejected = SubprocessPostgreSQLDumpAdapter(
        resolver,
        passfile_acl_verifier=lambda path: False,
        runner=lambda *args, **kwargs: pytest.fail("pg_dump must not run with broad ACL"),
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="ACL must restrict access"):
        rejected.dump(DatabaseIdentity("db.internal", "controlador"), tmp_path / "rejected.dump")

    seen = {}
    def runner(args, **kwargs):
        seen["called"] = True
        Path(args[args.index("--file") + 1]).write_bytes(b"custom dump")
        return SimpleNamespace(returncode=0)
    accepted = SubprocessPostgreSQLDumpAdapter(
        resolver,
        passfile_acl_verifier=lambda path: path == passfile,
        runner=runner,
    )
    accepted.dump(DatabaseIdentity("db.internal", "controlador"), tmp_path / "accepted.dump")
    assert seen["called"] is True


def test_windows_restore_requires_host_acl_verifier_before_s3_access(tmp_path, monkeypatch):
    passfile = tmp_path / "pgpass"
    passfile.write_text("restore.internal:5432:controlador_restore:restore:secret\\n", encoding="utf-8")
    cert = tmp_path / "root.crt"
    cert.write_text("test certificate placeholder", encoding="utf-8")
    monkeypatch.setattr(backup_adapters, "_is_windows", lambda: True)

    class NoS3Access:
        def get_object(self, **kwargs):
            pytest.fail("S3 must not be accessed before local passfile ACL validation")

    adapter = S3IsolatedPostgreSQLRestoreAdapter(
        NoS3Access(),
        lambda identity: {
            "PGHOST": identity.host,
            "PGDATABASE": identity.database,
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(cert),
            "PGPASSFILE": str(passfile),
        },
        integrity_verifier=lambda connection, expected: True,
        schema_version_provider=lambda connection: "26",
        database_evidence_provider=lambda identity: {
            "system_identifier": "1001" if identity.host == "source.internal" else "2002",
            "security_inventory_sha256": "c" * 64,
        },
    )
    with pytest.raises(BackupRestoreOrchestrationError, match="host-provided restrictive ACL verifier"):
        adapter.restore_and_verify(
            "s3://private-backups/controlador/db.dump?versionId=v-123",
            DatabaseIdentity("restore.internal", "controlador_restore"),
            "0" * 64,
            source_evidence=adapter.capture_source_evidence(
                DatabaseIdentity("source.internal", "controlador")
            ),
        )
