from __future__ import annotations

import base64
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.postgres_durability_attestation import verify_postgres_durability_attestation
from security.postgres_restore_drill_attestation import sign_restore_drill_receipt_with_kms
from security.postgres_durability_kms_signer import (
    PostgresDurabilitySigningError,
    sign_postgres_durability_manifest_with_kms,
)

SIGNING_ARN = "arn:aws:kms:us-east-1:123456789012:key/signing-key"
DATA_ARN = "arn:aws:kms:us-east-1:123456789012:key/data-key"
RESTORE_ATTESTOR_ARN = "arn:aws:kms:us-east-1:123456789012:key/restore-attestor"
OBJECT_REF = "s3://controlador-backups/postgresql/drill/backup.dump?versionId=v1"
ARCHIVE = b"verified postgres archive"
DIGEST = __import__("hashlib").sha256(ARCHIVE).hexdigest()


class FakeKms:
    def __init__(self, arn=SIGNING_ARN):
        self.private = Ed25519PrivateKey.generate()
        self.arn = arn
        self.calls = []

    def describe_key(self, **kwargs):
        return {"KeyMetadata": {
            "Arn": self.arn,
            "KeySpec": "ECC_NIST_EDWARDS25519",
            "KeyUsage": "SIGN_VERIFY",
            "Enabled": True,
        }}

    def get_public_key(self, **kwargs):
        der = self.private.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return {"PublicKey": der}

    def sign(self, **kwargs):
        self.calls.append(kwargs)
        return {"Signature": self.private.sign(kwargs["Message"])}


class FakeS3:
    def __init__(self, data=ARCHIVE, kms_arn=DATA_ARN, version="v1", mode="COMPLIANCE"):
        self.data, self.kms_arn, self.version, self.mode = data, kms_arn, version, mode
        self.calls = []

    def head_object(self, **kwargs):
        self.calls.append(("head", kwargs))
        return {
            "VersionId": self.version,
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": self.kms_arn,
            "ObjectLockMode": self.mode,
            "ContentLength": len(self.data),
        }

    def get_object_retention(self, **kwargs):
        self.calls.append(("retention", kwargs))
        return {"Retention": {
            "Mode": self.mode,
            "RetainUntilDate": datetime.now(timezone.utc) + timedelta(days=30),
        }}

    def get_object(self, **kwargs):
        self.calls.append(("get", kwargs))
        return {"Body": io.BytesIO(self.data)}


def evidence():
    restore = {
        "backup_sha256": DIGEST,
        "backup_id": "drill-test",
        "backup_size": len(ARCHIVE),
        "provider": "POSTGRESQL",
        "source_host": "db.example.test",
        "source_database": "controlador",
        "source_table_count": 3,
        "source_row_count": 12,
        "restored_table_count": 3,
        "restored_row_count": 12,
        "source_inventory_sha256": "b" * 64,
        "restored_inventory_sha256": "b" * 64,
        "restore_target_database": "restore_drill",
        "restore_target_host": "restore.db.example.test",
        "source_system_identifier": "100",
        "restore_system_identifier": "200",
        "source_security_inventory_sha256": "c" * 64,
        "restored_security_inventory_sha256": "c" * 64,
        "restore_completed_at": (datetime(2026, 12, 1, tzinfo=timezone.utc) - timedelta(minutes=2)).isoformat(),
        "status": "RESTORE_DRILL_PASSED",
        "restore_target_isolated": True,
    }
    offsite = {
        "backup_sha256": DIGEST,
        "object_ref": OBJECT_REF,
        "kms_key_ref": DATA_ARN,
        "status": "OFFSITE_BACKUP_VERIFIED",
        "offsite_verified": True,
        "kms_encryption_verified": True,
        "immutable_retention_verified": True,
    }
    return {
        "backup_sha256": DIGEST,
        "restore_drill": restore,
        "offsite_publication": offsite,
        "pg_dump_verified": True,
        "pg_restore_verified": True,
        "integrity_verified": True,
        "isolated_restore_verified": True,
        "offsite_verified": True,
        "kms_encryption_verified": True,
        "immutable_retention_verified": True,
        "production_durable_claim_trusted": False,
        "manifest_signed": False,
    }


def _sign(tmp_path, *, report=None, kms=None, s3=None, expected_arn=SIGNING_ARN, attestor=None):
    kms = kms or FakeKms()
    attestor = attestor or FakeKms(RESTORE_ATTESTOR_ARN)
    s3 = s3 or FakeS3()
    report = report or evidence()
    if "attestation" not in report["restore_drill"]:
        report["restore_drill"]["attestation"] = sign_restore_drill_receipt_with_kms(
            report["restore_drill"], kms_client=attestor,
            kms_key_id=RESTORE_ATTESTOR_ARN, expected_key_arn=RESTORE_ATTESTOR_ARN,
        )
    path = tmp_path / "manifest.json"
    result = sign_postgres_durability_manifest_with_kms(
        source_dsn="postgresql://backup:secret@db.example.test/controlador?sslmode=verify-full",
        restore_and_offsite_report=report or evidence(),
        kms_key_id=SIGNING_ARN,
        expected_signing_key_arn=expected_arn,
        manifest_path=path,
        kms_client=kms,
        s3_client=s3,
        expected_restore_attestor_key_arn=RESTORE_ATTESTOR_ARN,
        restore_attestor_kms_client=attestor,
        now=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    return result, path, kms, s3, attestor


def test_signer_independently_reads_exact_s3_version_and_manifest_is_accepted(tmp_path):
    result, path, kms, s3, _attestor = _sign(tmp_path)
    assert result["status"] == "DURABILITY_MANIFEST_SIGNED"
    assert path.stat().st_mode & 0o777 == 0o600
    assert [call[0] for call in s3.calls] == ["head", "retention", "get"]
    verified = verify_postgres_durability_attestation(
        path, result["public_key_b64"],
        expected_host="db.example.test",
        expected_database="controlador",
        expected_signing_key_ref=SIGNING_ARN,
        now=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    assert verified["verified"] is True
    assert verified["source_system_identifier"] == "100"
    assert verified["restore_system_identifier"] == "200"
    assert verified["security_inventory_sha256"] == "c" * 64
    assert kms.calls[0]["MessageType"] == "RAW"
    assert kms.calls[0]["SigningAlgorithm"] == "ED25519_SHA_512"


def test_signer_rejects_forged_report_when_s3_bytes_do_not_match(tmp_path):
    s3 = FakeS3(data=b"different archive")
    kms = FakeKms()
    with pytest.raises(PostgresDurabilitySigningError, match="checksum"):
        _sign(tmp_path, kms=kms, s3=s3)
    assert kms.calls == []


def test_signer_rejects_changed_object_version(tmp_path):
    s3 = FakeS3(version="attacker-version")
    kms = FakeKms()
    with pytest.raises(PostgresDurabilitySigningError, match="different object version"):
        _sign(tmp_path, kms=kms, s3=s3)
    assert kms.calls == []


def test_signer_rejects_wrong_kms_data_key_or_retention(tmp_path):
    kms = FakeKms()
    with pytest.raises(PostgresDurabilitySigningError, match="reported data-encryption key"):
        _sign(tmp_path, kms=kms, s3=FakeS3(kms_arn="arn:aws:kms:us-east-1:123456789012:key/other"))
    with pytest.raises(PostgresDurabilitySigningError, match="COMPLIANCE retention"):
        _sign(tmp_path, kms=kms, s3=FakeS3(mode="GOVERNANCE"))
    assert kms.calls == []


def test_signer_rejects_unapproved_kms_signing_key(tmp_path):
    kms = FakeKms(arn="arn:aws:kms:us-east-1:123456789012:key/attacker")
    with pytest.raises(PostgresDurabilitySigningError, match="identity or configuration"):
        _sign(tmp_path, kms=kms)
    assert kms.calls == []


def test_signer_rejects_incomplete_restore_evidence_before_kms_call(tmp_path):
    report = evidence()
    report["pg_restore_verified"] = False
    kms = FakeKms()
    with pytest.raises(PostgresDurabilitySigningError, match="incomplete"):
        _sign(tmp_path, report=report, kms=kms)
    assert kms.calls == []



def test_signer_rejects_restore_report_changed_after_separate_attestation(tmp_path):
    report = evidence()
    attestor = FakeKms(RESTORE_ATTESTOR_ARN)
    report["restore_drill"]["attestation"] = sign_restore_drill_receipt_with_kms(
        report["restore_drill"], kms_client=attestor,
        kms_key_id=RESTORE_ATTESTOR_ARN, expected_key_arn=RESTORE_ATTESTOR_ARN,
    )
    report["restore_drill"]["restore_target_host"] = "forged.restore.example.test"
    with pytest.raises(PostgresDurabilitySigningError, match="receipt is not trusted"):
        _sign(tmp_path, report=report, attestor=attestor)


def test_signer_rejects_restore_receipt_from_unapproved_identity(tmp_path):
    report = evidence()
    rogue = FakeKms("arn:aws:kms:us-east-1:123456789012:key/rogue")
    report["restore_drill"]["attestation"] = sign_restore_drill_receipt_with_kms(
        report["restore_drill"], kms_client=rogue,
        kms_key_id=rogue.arn, expected_key_arn=rogue.arn,
    )
    with pytest.raises(PostgresDurabilitySigningError, match="receipt is not trusted"):
        _sign(tmp_path, report=report, attestor=rogue)
