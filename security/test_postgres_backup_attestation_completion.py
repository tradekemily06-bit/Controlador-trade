from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.postgres_backup_attestation_completion import (
    PostgresBackupAttestationCompletionService,
    PostgresBackupCompletionError,
    PostgresBackupLeaseNoLongerCurrent,
)


HOST = "db.example.test"
DATABASE = "controlador"
SIGNING_ARN = "arn:aws:kms:sa-east-1:111122223333:key/signing-key"
OBJECT_REF = "s3://private-backups/controlador/backup.dump?versionId=immutable-v1"


def signed_manifest(private_key):
    now = datetime.now(timezone.utc)
    payload = {
        "schema_version": 4,
        "provider": "POSTGRESQL",
        "source_system_identifier": "1001",
        "restore_system_identifier": "2002",
        "source_security_inventory_sha256": "c" * 64,
        "restored_security_inventory_sha256": "c" * 64,
        "database_host": HOST,
        "database_name": DATABASE,
        "restore_target_database": "controlador_restore",
        "restore_target_host": "restore.db.example.test",
        "restore_completed_at": (now - timedelta(minutes=2)).isoformat(),
        "pg_dump_verified": True,
        "pg_restore_verified": True,
        "integrity_verified": True,
        "offsite_verified": True,
        "immutable_retention_verified": True,
        "kms_encryption_verified": True,
        "isolated_restore_verified": True,
        "backup_sha256": "a" * 64,
        "offsite_object_ref": OBJECT_REF,
        "backup_size": 1234,
        "kms_key_ref": "arn:aws:kms:sa-east-1:111122223333:key/data-key",
        "signing_key_ref": SIGNING_ARN,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(days=7)).isoformat(),
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    payload["signature"] = base64.b64encode(private_key.sign(canonical)).decode("ascii")
    return payload


def public_key_b64(private_key):
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(raw).decode("ascii")


class FakeCursor:
    def __init__(self, result=True):
        self.result = result
        self.statement = None
        self.parameters = None
        self.closed = False

    def execute(self, statement, parameters=None):
        self.statement = statement
        self.parameters = parameters

    def fetchone(self):
        return (self.result,)

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, result=True):
        self.cursor_instance = FakeCursor(result)
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class FakeBody:
    def __init__(self, payload):
        self.payload = payload

    def read(self, limit):
        return self.payload[:limit]

    def close(self):
        pass


class FakeS3Reader:
    def __init__(self, payload, *, object_lock_mode="COMPLIANCE", metadata_sha256=None):
        self.payload = payload
        self.version_id = "manifest-version-verified"
        self.head_version_requested = None
        self.object_lock_mode = object_lock_mode
        self.metadata_sha256 = metadata_sha256 or hashlib.sha256(payload).hexdigest()
        self.retention_until = datetime.now(timezone.utc) + timedelta(days=7)

    def head_object(self, *, Bucket, Key, VersionId=None):
        if Key.startswith("attestations/"):
            self.head_version_requested = VersionId
            return {
                "VersionId": self.version_id,
                "ContentLength": len(self.payload),
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": "arn:aws:kms:sa-east-1:111122223333:key/data-key",
                "ObjectLockMode": self.object_lock_mode,
                "ObjectLockRetainUntilDate": self.retention_until,
                "Metadata": {"manifest-sha256": self.metadata_sha256},
            }
        return {
            "VersionId": "immutable-v1",
            "ContentLength": 1234,
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": "arn:aws:kms:sa-east-1:111122223333:key/data-key",
            "ObjectLockMode": self.object_lock_mode,
            "ObjectLockRetainUntilDate": datetime.now(timezone.utc) + timedelta(days=7),
            "Metadata": {"sha256": "a" * 64},
        }

    def get_object(self, *, Bucket, Key, VersionId):
        return {"VersionId": VersionId, "Body": FakeBody(self.payload)}


class FakeFactory:
    shared_database = True
    backup_control_attestation_completion_allowed = True

    def __init__(self, result=True):
        self.connection = FakeConnection(result)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.connection


def service(factory, private_key, s3_client=None):
    return PostgresBackupAttestationCompletionService(
        factory,
        durability_public_key_b64=public_key_b64(private_key),
        expected_host=HOST,
        expected_database=DATABASE,
        expected_signing_key_ref=SIGNING_ARN,
        s3_client=s3_client,
    )


def test_verified_signed_manifest_completes_run_without_returning_lease_token(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    factory = FakeFactory()
    token = b"t" * 32
    run_id = uuid4()

    result = service(factory, private_key).verify_and_complete(
        run_id=run_id,
        lease_token=token,
        fencing_token=7,
        manifest_path=path,
    )

    assert result["status"] == "COMPLETED"
    assert result["run_id"] == str(run_id)
    assert result["object_version"] == "immutable-v1"
    assert result["lease_token_returned"] is False
    assert factory.connection.committed is True
    assert factory.connection.rolled_back is False
    assert factory.connection.closed is True
    assert factory.connection.cursor_instance.closed is True
    assert "backup_control.complete_backup_run" in factory.connection.cursor_instance.statement
    parameters = factory.connection.cursor_instance.parameters
    assert parameters[1] == token
    assert parameters[2] == 7
    assert parameters[3] == "a" * 64
    assert parameters[4] == OBJECT_REF
    assert parameters[5] == "immutable-v1"
    assert parameters[6] == result["restore_evidence_sha256"]
    assert parameters[7] == result["attestation_ref"]
    assert parameters[8] is None


def test_content_addressed_s3_manifest_reference_is_bound_to_run_and_file_hash(tmp_path):
    import hashlib

    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    run_id = uuid4()
    file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    reference = f"s3://private-backups/attestations/{run_id}/{file_digest}.json"
    factory = FakeFactory()

    s3_reader = FakeS3Reader(path.read_bytes())
    result = service(factory, private_key, s3_reader).verify_and_complete(
        run_id=run_id,
        lease_token=b"t" * 32,
        fencing_token=4,
        manifest_path=path,
        attestation_ref=reference,
        attestation_object_version="manifest-version-verified",
    )

    assert s3_reader.head_version_requested == "manifest-version-verified"
    assert result["attestation_ref"] == reference
    assert result["manifest_s3_version_id"] == "manifest-version-verified"
    assert factory.connection.cursor_instance.parameters[7] == reference
    assert factory.connection.cursor_instance.parameters[8] == "manifest-version-verified"



def test_content_addressed_s3_manifest_requires_exact_version_before_readback(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    run_id = uuid4()
    file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    reference = f"s3://private-backups/attestations/{run_id}/{file_digest}.json"
    factory = FakeFactory()
    s3_reader = FakeS3Reader(path.read_bytes())

    with pytest.raises(PostgresBackupCompletionError, match="exact S3 manifest version identifier is required"):
        service(factory, private_key, s3_reader).verify_and_complete(
            run_id=run_id,
            lease_token=b"t" * 32,
            fencing_token=4,
            manifest_path=path,
            attestation_ref=reference,
        )

    assert s3_reader.head_version_requested is None
    assert factory.calls == 0


def test_content_addressed_manifest_rejects_unexpected_exact_s3_version(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    run_id = uuid4()
    file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    reference = f"s3://private-backups/attestations/{run_id}/{file_digest}.json"
    factory = FakeFactory()
    s3_reader = FakeS3Reader(path.read_bytes())

    with pytest.raises(PostgresBackupCompletionError, match="metadata, KMS encryption"):
        service(factory, private_key, s3_reader).verify_and_complete(
            run_id=run_id,
            lease_token=b"t" * 32,
            fencing_token=4,
            manifest_path=path,
            attestation_ref=reference,
            attestation_object_version="unexpected-version",
        )

    assert s3_reader.head_version_requested == "unexpected-version"
    assert factory.calls == 0


def test_content_addressed_s3_manifest_readback_rejects_tampered_bytes(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    run_id = uuid4()
    file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    reference = f"s3://private-backups/attestations/{run_id}/{file_digest}.json"
    tampered = path.read_bytes() + b"tamper"
    factory = FakeFactory()

    with pytest.raises(PostgresBackupCompletionError, match="read-back checksum"):
        service(factory, private_key, FakeS3Reader(tampered, metadata_sha256=file_digest)).verify_and_complete(
            run_id=run_id,
            lease_token=b"t" * 32,
            fencing_token=4,
            manifest_path=path,
            attestation_ref=reference,
            attestation_object_version="manifest-version-verified",
        )

    assert factory.calls == 0


def test_content_addressed_s3_manifest_requires_compliance_retention(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    run_id = uuid4()
    file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    reference = f"s3://private-backups/attestations/{run_id}/{file_digest}.json"
    factory = FakeFactory()

    with pytest.raises(PostgresBackupCompletionError, match="COMPLIANCE retention"):
        service(factory, private_key, FakeS3Reader(path.read_bytes(), object_lock_mode="GOVERNANCE")).verify_and_complete(
            run_id=run_id,
            lease_token=b"t" * 32,
            fencing_token=4,
            manifest_path=path,
            attestation_ref=reference,
            attestation_object_version="manifest-version-verified",
        )

    assert factory.calls == 0


def test_content_addressed_s3_manifest_reference_rejects_wrong_run_or_digest(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    factory = FakeFactory()

    with pytest.raises(PostgresBackupCompletionError, match="content-addressed"):
        service(factory, private_key).verify_and_complete(
            run_id=uuid4(),
            lease_token=b"t" * 32,
            fencing_token=4,
            manifest_path=path,
            attestation_ref="s3://private-backups/attestations/wrong-run/" + "0" * 64 + ".json",
        )

    assert factory.calls == 0


def test_invalid_manifest_is_rejected_before_database_connection(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    manifest = signed_manifest(private_key)
    manifest["backup_sha256"] = "b" * 64
    path = tmp_path / "tampered.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    factory = FakeFactory()

    with pytest.raises(PostgresBackupCompletionError, match="evidence was rejected"):
        service(factory, private_key).verify_and_complete(
            run_id=uuid4(),
            lease_token=b"t" * 32,
            fencing_token=1,
            manifest_path=path,
        )

    assert factory.calls == 0


def test_stale_database_lease_rolls_back_and_does_not_claim_success(tmp_path):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    factory = FakeFactory(result=False)

    with pytest.raises(PostgresBackupLeaseNoLongerCurrent, match="lease is stale"):
        service(factory, private_key).verify_and_complete(
            run_id=uuid4(),
            lease_token=b"t" * 32,
            fencing_token=2,
            manifest_path=path,
        )

    assert factory.connection.rolled_back is True
    assert factory.connection.committed is False
    assert factory.connection.closed is True


def test_service_requires_explicit_shared_verifier_authority():
    class UntrustedFactory:
        shared_database = True
        backup_control_attestation_completion_allowed = False

        def __call__(self):
            raise AssertionError("must not open a connection")

    private_key = Ed25519PrivateKey.generate()
    with pytest.raises(ValueError, match="verifier authority"):
        service(UntrustedFactory(), private_key)


@pytest.mark.parametrize(
    ("lease_token", "fencing_token"),
    [(b"short", 1), (b"t" * 32, 0), (b"t" * 32, True)],
)
def test_invalid_lease_credentials_are_rejected_before_manifest_or_database(
    tmp_path, lease_token, fencing_token
):
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability.json"
    path.write_text(json.dumps(signed_manifest(private_key)), encoding="utf-8")
    factory = FakeFactory()

    with pytest.raises(ValueError):
        service(factory, private_key).verify_and_complete(
            run_id=uuid4(),
            lease_token=lease_token,
            fencing_token=fencing_token,
            manifest_path=path,
        )

    assert factory.calls == 0
