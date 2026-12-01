from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.postgres_durability_attestation import verify_postgres_durability_attestation
from security.postgres_durability_kms_signer import (
    PostgresDurabilitySigningError,
    sign_postgres_durability_manifest_with_kms,
)


class FakeKms:
    def __init__(self):
        self.private = Ed25519PrivateKey.generate()
        self.calls = []

    def describe_key(self, **kwargs):
        return {"KeyMetadata": {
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


def evidence():
    digest = "a" * 64
    restore = {
        "backup_sha256": digest,
        "restore_target_database": "restore_drill",
        "restore_target_host": "restore.db.example.test",
        "status": "RESTORE_DRILL_PASSED",
        "restore_target_isolated": True,
    }
    offsite = {
        "backup_sha256": digest,
        "object_ref": "s3://controlador-backups/postgresql/drill/backup.dump?versionId=v1",
        "kms_key_ref": "arn:aws:kms:us-east-1:123456789012:key/data-key",
        "status": "OFFSITE_BACKUP_VERIFIED",
        "offsite_verified": True,
        "kms_encryption_verified": True,
        "immutable_retention_verified": True,
    }
    return {
        "backup_sha256": digest,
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


def test_kms_signer_creates_manifest_accepted_by_application_verifier(tmp_path):
    kms = FakeKms()
    path = tmp_path / "manifest.json"
    report = sign_postgres_durability_manifest_with_kms(
        source_dsn="postgresql://backup:secret@db.example.test/controlador?sslmode=verify-full",
        restore_and_offsite_report=evidence(),
        kms_key_id="arn:aws:kms:us-east-1:123456789012:key/signing-key",
        manifest_path=path,
        kms_client=kms,
        now=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )

    assert report["status"] == "DURABILITY_MANIFEST_SIGNED"
    assert report["production_durable_claim_trusted"] is True
    assert path.stat().st_mode & 0o777 == 0o600
    verified = verify_postgres_durability_attestation(
        path,
        report["public_key_b64"],
        expected_host="db.example.test",
        expected_database="controlador",
        now=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    assert verified["verified"] is True
    assert kms.calls[0]["MessageType"] == "RAW"
    assert kms.calls[0]["SigningAlgorithm"] == "ED25519_SHA_512"


def test_signer_rejects_incomplete_evidence_before_kms_call(tmp_path):
    kms = FakeKms()
    report = evidence()
    report["pg_restore_verified"] = False
    with pytest.raises(PostgresDurabilitySigningError, match="incomplete"):
        sign_postgres_durability_manifest_with_kms(
            source_dsn="postgresql://backup:secret@db.example.test/controlador?sslmode=verify-full",
            restore_and_offsite_report=report,
            kms_key_id="arn:aws:kms:us-east-1:123456789012:key/signing-key",
            manifest_path=tmp_path / "manifest.json",
            kms_client=kms,
        )
    assert kms.calls == []


def test_signer_rejects_mismatched_offsite_checksum(tmp_path):
    kms = FakeKms()
    report = evidence()
    report["offsite_publication"]["backup_sha256"] = "b" * 64
    with pytest.raises(PostgresDurabilitySigningError, match="checksum"):
        sign_postgres_durability_manifest_with_kms(
            source_dsn="postgresql://backup:secret@db.example.test/controlador?sslmode=verify-full",
            restore_and_offsite_report=report,
            kms_key_id="arn:aws:kms:us-east-1:123456789012:key/signing-key",
            manifest_path=tmp_path / "manifest.json",
            kms_client=kms,
        )
    assert kms.calls == []
