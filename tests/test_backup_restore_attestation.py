from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.backup_restore_attestation import (
    BackupRestoreAttestationError,
    canonical_attestation_bytes,
    create_backup_restore_attestation_from_durability_manifest,
    sign_backup_restore_attestation,
    verify_backup_restore_attestation,
)


NOW = datetime.now(timezone.utc)
PRIVATE_KEY = Ed25519PrivateKey.generate()
PUBLIC_KEY = PRIVATE_KEY.public_key()
PUBLIC_BYTES = PUBLIC_KEY.public_bytes(
    encoding=serialization.Encoding.Raw,
    format=serialization.PublicFormat.Raw,
)


def _envelope(**overrides):
    payload = {
        "attestation_id": "restore-proof-2026-12-02-001",
        "backup_id": "pg-backup-001",
        "backup_object_version": "version-42",
        "backup_sha256": "a" * 64,
        "evidence_reference": "evidence://restore-run/001",
        "evidence_sha256": "b" * 64,
        "expires_at": (NOW + timedelta(days=2)).isoformat(),
        "issued_at": (NOW - timedelta(minutes=5)).isoformat(),
        "restore_completed_at": (NOW - timedelta(minutes=10)).isoformat(),
        "restore_succeeded": True,
        "restore_target_database_id": "isolated-restore-db",
        "schema_version": "migration-25",
        "signer_key_id": "backup-signer-v1",
        "source_database_id": "production-source-db",
        "source_system_identifier": "1001",
        "restore_system_identifier": "2002",
        "security_inventory_sha256": "c" * 64,
    }
    payload.update(overrides)
    signature = PRIVATE_KEY.sign(canonical_attestation_bytes(payload))
    return {"payload": payload, "signature": base64.b64encode(signature).decode("ascii")}


def _verify(envelope):
    return verify_backup_restore_attestation(
        envelope,
        trusted_public_keys={"backup-signer-v1": PUBLIC_BYTES},
        now=NOW,
    )


def _signed_durability_manifest(**overrides):
    manifest = {
        "schema_version": 4,
        "provider": "POSTGRESQL",
        "signing_key_ref": "arn:aws:kms:us-east-1:123456789012:key/manifest-signing",
        "database_host": "source.postgres.internal",
        "database_name": "controlador",
        "pg_dump_verified": True,
        "pg_restore_verified": True,
        "integrity_verified": True,
        "offsite_verified": True,
        "immutable_retention_verified": True,
        "kms_encryption_verified": True,
        "isolated_restore_verified": True,
        "restore_target_database": "controlador_restore",
        "restore_target_host": "restore.postgres.internal",
        "offsite_object_ref": "s3://controlador-backups/controlador/backups/run-001.ctbackup?versionId=object-version-7",
        "kms_key_ref": "arn:aws:kms:us-east-1:123456789012:key/backup-encryption",
        "backup_size": 12345,
        "backup_sha256": "a" * 64,
        "issued_at": (NOW - timedelta(minutes=5)).isoformat(),
        "expires_at": (NOW + timedelta(days=2)).isoformat(),
        "restore_completed_at": (NOW - timedelta(minutes=10)).isoformat(),
        "source_system_identifier": "1001",
        "restore_system_identifier": "2002",
        "source_security_inventory_sha256": "c" * 64,
        "restored_security_inventory_sha256": "c" * 64,
    }
    manifest.update(overrides)
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return {
        **manifest,
        "signature": base64.b64encode(PRIVATE_KEY.sign(canonical)).decode("ascii"),
    }


def test_runtime_attestation_is_derived_only_from_verified_durability_manifest(tmp_path):
    manifest_path = tmp_path / "durability-manifest.json"
    manifest_path.write_text(json.dumps(_signed_durability_manifest()), encoding="utf-8")
    public_key_b64 = base64.b64encode(
        PUBLIC_KEY.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode("ascii")

    envelope = create_backup_restore_attestation_from_durability_manifest(
        manifest_path,
        durability_public_key_b64=public_key_b64,
        expected_host="source.postgres.internal",
        expected_database="controlador",
        expected_signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/manifest-signing",
        signer_key_id="backup-signer-v1",
        signing_key=PRIVATE_KEY,
    )
    verified = _verify(envelope)
    assert verified.backup_object_version == "object-version-7"
    assert verified.restore_target_database_id == "restore.postgres.internal/controlador_restore"
    assert verified.source_system_identifier == "1001"
    assert verified.restore_system_identifier == "2002"
    assert verified.security_inventory_sha256 == "c" * 64


def test_runtime_attestation_generation_requires_restore_completion_evidence(tmp_path):
    manifest_path = tmp_path / "durability-manifest.json"
    manifest_path.write_text(
        json.dumps(_signed_durability_manifest(restore_completed_at=None)),
        encoding="utf-8",
    )
    public_key_b64 = base64.b64encode(
        PUBLIC_KEY.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode("ascii")
    with pytest.raises(BackupRestoreAttestationError, match="restore_completed_at"):
        create_backup_restore_attestation_from_durability_manifest(
            manifest_path,
            durability_public_key_b64=public_key_b64,
            expected_host="source.postgres.internal",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/manifest-signing",
            signer_key_id="backup-signer-v1",
            signing_key=PRIVATE_KEY,
        )


def test_pipeline_signer_emits_envelope_accepted_by_runtime_verifier():
    payload = _envelope()["payload"]
    envelope = sign_backup_restore_attestation(payload, signing_key=PRIVATE_KEY)
    verified = _verify(envelope)
    assert verified.attestation_id == payload["attestation_id"]
    assert envelope["payload"] == payload


def test_pipeline_signer_rejects_missing_claims():
    payload = _envelope()["payload"]
    del payload["backup_sha256"]
    with pytest.raises(BackupRestoreAttestationError, match="complete backup/restore claims"):
        sign_backup_restore_attestation(payload, signing_key=PRIVATE_KEY)


def test_valid_ed25519_attestation_returns_immutable_verified_evidence():
    verified = _verify(_envelope())
    assert verified.attestation_id == "restore-proof-2026-12-02-001"
    assert verified.source_database_id == "production-source-db"
    assert verified.restore_target_database_id == "isolated-restore-db"
    assert verified.signer_key_id == "backup-signer-v1"
    assert len(verified.payload_sha256) == 64


def test_signature_rejects_payload_tampering():
    envelope = _envelope()
    envelope["payload"]["restore_succeeded"] = False
    with pytest.raises(BackupRestoreAttestationError, match="signature is invalid"):
        _verify(envelope)


def test_signature_rejects_unknown_signer():
    envelope = _envelope()
    with pytest.raises(BackupRestoreAttestationError, match="not trusted"):
        verify_backup_restore_attestation(
            envelope, trusted_public_keys={"different-key": PUBLIC_BYTES}, now=NOW
        )


def test_signature_rejects_malformed_base64():
    envelope = _envelope()
    envelope["signature"] = "not-base64!"
    with pytest.raises(BackupRestoreAttestationError, match="signature is invalid"):
        _verify(envelope)


def test_expired_attestation_is_rejected():
    envelope = _envelope(expires_at=NOW.isoformat())
    with pytest.raises(BackupRestoreAttestationError, match="expired"):
        _verify(envelope)


def test_attestation_with_excessive_validity_window_is_rejected():
    envelope = _envelope(expires_at=(NOW + timedelta(days=8)).isoformat())
    with pytest.raises(BackupRestoreAttestationError, match="validity window"):
        _verify(envelope)


def test_old_attestation_is_rejected():
    old = NOW - timedelta(days=8)
    envelope = _envelope(
        issued_at=(old).isoformat(),
        restore_completed_at=(old - timedelta(minutes=5)).isoformat(),
        expires_at=(old + timedelta(days=2)).isoformat(),
    )
    with pytest.raises(BackupRestoreAttestationError, match="expired|too old"):
        _verify(envelope)


def test_future_issued_attestation_is_rejected():
    envelope = _envelope(
        issued_at=(NOW + timedelta(hours=1)).isoformat(),
        restore_completed_at=(NOW + timedelta(minutes=55)).isoformat(),
        expires_at=(NOW + timedelta(days=1)).isoformat(),
    )
    with pytest.raises(BackupRestoreAttestationError, match="future"):
        _verify(envelope)


def test_restore_must_be_explicitly_successful():
    envelope = _envelope(restore_succeeded=False)
    with pytest.raises(BackupRestoreAttestationError, match="not explicitly successful"):
        _verify(envelope)


def test_restore_target_must_differ_from_source():
    envelope = _envelope(restore_target_database_id="production-source-db")
    with pytest.raises(BackupRestoreAttestationError, match="isolated"):
        _verify(envelope)


def test_required_claims_cannot_be_omitted():
    envelope = _envelope()
    del envelope["payload"]["evidence_sha256"]
    with pytest.raises(BackupRestoreAttestationError, match="fields mismatch"):
        _verify(envelope)


def test_unknown_claims_are_rejected():
    envelope = _envelope(unreviewed_claim="must-not-be-ignored")
    with pytest.raises(BackupRestoreAttestationError, match="fields mismatch"):
        _verify(envelope)


def test_naive_timestamps_are_rejected():
    envelope = _envelope(issued_at="2026-12-02T19:55:00")
    with pytest.raises(BackupRestoreAttestationError, match="timezone"):
        _verify(envelope)


def test_restore_completion_cannot_postdate_attestation():
    envelope = _envelope(restore_completed_at=(NOW - timedelta(minutes=1)).isoformat())
    with pytest.raises(BackupRestoreAttestationError, match="after attestation"):
        _verify(envelope)


def test_untrusted_key_material_type_is_rejected():
    envelope = _envelope()
    with pytest.raises(BackupRestoreAttestationError, match="signature is invalid"):
        verify_backup_restore_attestation(
            envelope, trusted_public_keys={"backup-signer-v1": object()}, now=NOW
        )

@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source_system_identifier": "2002"}, "belongs to the source PostgreSQL cluster"),
        ({"source_security_inventory_sha256": "d" * 64}, "differs from source"),
        ({"restored_security_inventory_sha256": None}, "evidence is missing or invalid"),
    ],
)
def test_durability_manifest_requires_distinct_clusters_and_matching_security_inventory(
    tmp_path, overrides, message
):
    manifest_path = tmp_path / "durability-manifest.json"
    manifest_path.write_text(
        json.dumps(_signed_durability_manifest(**overrides)), encoding="utf-8"
    )
    public_key_b64 = base64.b64encode(PUBLIC_BYTES).decode("ascii")
    with pytest.raises(BackupRestoreAttestationError, match=message):
        create_backup_restore_attestation_from_durability_manifest(
            manifest_path,
            durability_public_key_b64=public_key_b64,
            expected_host="source.postgres.internal",
            expected_database="controlador",
            expected_signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/manifest-signing",
            signer_key_id="backup-signer-v1",
            signing_key=PRIVATE_KEY,
        )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source_system_identifier": "0"}, "cluster identity evidence is invalid"),
        ({"security_inventory_sha256": "not-a-sha256-digest"}, "security inventory digest is invalid"),
    ],
)
def test_runtime_attestation_rejects_invalid_cluster_and_security_claims(overrides, message):
    envelope = _envelope(**overrides)
    with pytest.raises(BackupRestoreAttestationError, match=message):
        _verify(envelope)
