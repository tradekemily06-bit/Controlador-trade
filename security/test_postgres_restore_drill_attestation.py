from __future__ import annotations

import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from security.postgres_restore_drill_attestation import (
    PostgresRestoreAttestationError,
    sign_restore_drill_receipt_with_kms,
    verify_restore_drill_receipt_with_kms,
)

ARN = "arn:aws:kms:us-east-1:123456789012:key/restore-attestor"


class FakeKms:
    def __init__(self, arn=ARN):
        self.arn = arn
        self.private = Ed25519PrivateKey.generate()
        self.sign_calls = 0

    def describe_key(self, **kwargs):
        return {"KeyMetadata": {"Arn": self.arn, "KeySpec": "ECC_NIST_EDWARDS25519", "KeyUsage": "SIGN_VERIFY", "Enabled": True}}

    def sign(self, **kwargs):
        self.sign_calls += 1
        return {"Signature": self.private.sign(kwargs["Message"])}

    def get_public_key(self, **kwargs):
        return {"PublicKey": self.private.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )}


def report():
    return {
        "status": "RESTORE_DRILL_PASSED", "provider": "POSTGRESQL",
        "source_host": "db.example.test", "source_database": "controlador",
        "backup_id": "drill-1", "backup_sha256": "a" * 64, "backup_size": 1024,
        "source_table_count": 3, "source_row_count": 25, "restored_table_count": 3, "restored_row_count": 25,
        "source_inventory_sha256": "b" * 64, "restored_inventory_sha256": "b" * 64,
        "restore_target_database": "restore_db", "restore_target_host": "restore.example.test",
        "source_system_identifier": "100", "restore_system_identifier": "200",
        "source_security_inventory_sha256": "c" * 64,
        "restored_security_inventory_sha256": "c" * 64,
        "restore_target_isolated": True,
        "restore_completed_at": "2026-12-17T00:00:00+00:00",
    }


def test_separate_kms_identity_signs_and_verifies_restore_receipt():
    kms = FakeKms()
    item = report()
    item["attestation"] = sign_restore_drill_receipt_with_kms(
        item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
    )
    verify_restore_drill_receipt_with_kms(item, kms_client=kms, expected_key_arn=ARN)
    assert kms.sign_calls == 1


def test_receipt_rejects_payload_tampering():
    kms = FakeKms()
    item = report()
    item["attestation"] = sign_restore_drill_receipt_with_kms(
        item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
    )
    item["restore_target_host"] = "attacker.example.test"
    with pytest.raises(PostgresRestoreAttestationError):
        verify_restore_drill_receipt_with_kms(item, kms_client=kms, expected_key_arn=ARN)


def test_receipt_rejects_unapproved_signing_key():
    kms = FakeKms("arn:aws:kms:us-east-1:123456789012:key/rogue")
    with pytest.raises(PostgresRestoreAttestationError, match="not authorized"):
        sign_restore_drill_receipt_with_kms(
            report(), kms_client=kms, kms_key_id=kms.arn, expected_key_arn=ARN,
        )
    assert kms.sign_calls == 0


def test_receipt_rejects_inventory_digest_mismatch_before_signing():
    kms = FakeKms()
    item = report()
    item["restored_inventory_sha256"] = "c" * 64
    with pytest.raises(PostgresRestoreAttestationError, match="inventory"):
        sign_restore_drill_receipt_with_kms(
            item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
        )
    assert kms.sign_calls == 0


def test_receipt_rejects_boolean_source_row_count():
    kms = FakeKms()
    item = report()
    item["source_row_count"] = True
    with pytest.raises(PostgresRestoreAttestationError, match="inventory"):
        sign_restore_drill_receipt_with_kms(
            item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
        )
    assert kms.sign_calls == 0


def test_restore_receipt_rejects_same_cluster_identity_before_kms_signing():
    kms = FakeKms()
    item = report()
    item["restore_system_identifier"] = item["source_system_identifier"]

    with pytest.raises(PostgresRestoreAttestationError, match="source PostgreSQL cluster"):
        sign_restore_drill_receipt_with_kms(
            item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
        )

    assert kms.sign_calls == 0


def test_restore_receipt_rejects_missing_cluster_identity_before_kms_signing():
    kms = FakeKms()
    item = report()
    item.pop("restore_system_identifier")

    with pytest.raises(PostgresRestoreAttestationError, match="cluster identity"):
        sign_restore_drill_receipt_with_kms(
            item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
        )

    assert kms.sign_calls == 0


def test_restore_receipt_rejects_mismatched_security_inventory_before_kms_signing():
    kms = FakeKms()
    item = report()
    item["restored_security_inventory_sha256"] = "d" * 64

    with pytest.raises(PostgresRestoreAttestationError, match="security-policy inventory"):
        sign_restore_drill_receipt_with_kms(
            item, kms_client=kms, kms_key_id=ARN, expected_key_arn=ARN,
        )

    assert kms.sign_calls == 0
