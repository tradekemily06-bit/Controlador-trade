from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.backup_restore_attestation import verify_backup_restore_attestation
from security.postgres_backup_restore_orchestrator import (
    BackupRestoreOrchestrationError,
    DatabaseIdentity,
    DatabaseSecurityEvidence,
    IsolatedRestoreEvidence,
    StoredBackupEvidence,
    run_postgres_backup_restore_drill,
)


class FakeDump:
    def dump(self, source: DatabaseIdentity, destination: Path) -> None:
        destination.write_bytes(b"verified custom-format postgres dump")


class FakeObjectStore:
    def __init__(self, *, lock_mode: str = "COMPLIANCE") -> None:
        self.lock_mode = lock_mode
        self.uploaded = False

    def upload_and_verify(self, artifact, *, kms_key_ref: str, retain_until: datetime):
        self.uploaded = True
        return StoredBackupEvidence(
            object_ref="s3://controlled-backups/tenant-db.dump?versionId=version-0001",
            kms_key_ref=kms_key_ref,
            backup_sha256=artifact.sha256,
            offsite_verified=True,
            immutable_retention_verified=True,
            kms_encryption_verified=True,
            object_lock_mode=self.lock_mode,
            retention_until=retain_until,
        )


class FakeRestore:
    def __init__(self, completed_at: datetime) -> None:
        self.completed_at = completed_at

    def capture_source_evidence(self, source):
        assert source.host == "primary.db.internal"
        return DatabaseSecurityEvidence(
            system_identifier="1001",
            security_inventory_sha256="c" * 64,
        )

    def restore_and_verify(self, object_ref, target, expected_sha256, *, source_evidence):
        assert object_ref.endswith("versionId=version-0001")
        assert len(expected_sha256) == 64
        return IsolatedRestoreEvidence(
            target=target,
            completed_at=self.completed_at,
            pg_restore_verified=True,
            integrity_verified=True,
            isolated_restore_verified=True,
            schema_version="26",
            source_system_identifier=source_evidence.system_identifier,
            restore_system_identifier="2002",
            source_security_inventory_sha256=source_evidence.security_inventory_sha256,
            restored_security_inventory_sha256="c" * 64,
        )


class FakeSigner:
    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self.private_key = private_key

    def sign_ed25519(self, canonical_payload: bytes) -> str:
        return base64.b64encode(self.private_key.sign(canonical_payload)).decode("ascii")


def _run(tmp_path: Path, *, lock_mode: str = "COMPLIANCE") -> Path:
    source = DatabaseIdentity("primary.db.internal", "controlador")
    target = DatabaseIdentity("isolated-restore.internal", "controlador_restore")
    start = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    clock_values = iter((start, start + timedelta(minutes=8)))
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "durability-manifest.json"
    result = run_postgres_backup_restore_drill(
        source=source,
        restore_target=target,
        dump_adapter=FakeDump(),
        object_store=FakeObjectStore(lock_mode=lock_mode),
        restore_adapter=FakeRestore(start + timedelta(minutes=7)),
        manifest_signer=FakeSigner(private_key),
        manifest_public_key=private_key.public_key(),
        manifest_path=path,
        kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/kms-test",
        signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/signing-test",
        clock=lambda: next(clock_values),
    )
    assert result["verified"] is True
    return path


def test_orchestrator_writes_manifest_only_after_verified_isolated_restore(tmp_path):
    path = _run(tmp_path)
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600


def test_orchestrator_rejects_non_compliance_object_lock(tmp_path):
    source = DatabaseIdentity("primary.db.internal", "controlador")
    target = DatabaseIdentity("isolated-restore.internal", "controlador_restore")
    start = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "must-not-exist.json"
    with pytest.raises(BackupRestoreOrchestrationError, match="COMPLIANCE"):
        run_postgres_backup_restore_drill(
            source=source,
            restore_target=target,
            dump_adapter=FakeDump(),
            object_store=FakeObjectStore(lock_mode="GOVERNANCE"),
            restore_adapter=FakeRestore(start + timedelta(minutes=1)),
            manifest_signer=FakeSigner(private_key),
            manifest_public_key=private_key.public_key(),
            manifest_path=path,
            kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/kms-test",
            signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/signing-test",
            clock=lambda: start + timedelta(minutes=2),
        )
    assert not path.exists()


def test_orchestrator_rejects_same_source_and_restore_host(tmp_path):
    identity = DatabaseIdentity("same.db.internal", "controlador")
    private_key = Ed25519PrivateKey.generate()
    with pytest.raises(BackupRestoreOrchestrationError, match="different host"):
        run_postgres_backup_restore_drill(
            source=identity,
            restore_target=DatabaseIdentity("same.db.internal", "restore"),
            dump_adapter=FakeDump(),
            object_store=FakeObjectStore(),
            restore_adapter=FakeRestore(datetime.now(timezone.utc)),
            manifest_signer=FakeSigner(private_key),
            manifest_public_key=private_key.public_key(),
            manifest_path=tmp_path / "unused.json",
            kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/kms-test",
            signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/signing-test",
        )


def test_orchestrator_rejects_restore_evidence_after_manifest_clock(tmp_path):
    source = DatabaseIdentity("primary.db.internal", "controlador")
    target = DatabaseIdentity("isolated-restore.internal", "controlador_restore")
    start = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    private_key = Ed25519PrivateKey.generate()
    path = tmp_path / "future-restore.json"
    with pytest.raises(BackupRestoreOrchestrationError, match="after manifest issuance"):
        run_postgres_backup_restore_drill(
            source=source,
            restore_target=target,
            dump_adapter=FakeDump(),
            object_store=FakeObjectStore(),
            restore_adapter=FakeRestore(start + timedelta(minutes=3)),
            manifest_signer=FakeSigner(private_key),
            manifest_public_key=private_key.public_key(),
            manifest_path=path,
            kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/kms-test",
            signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/signing-test",
            clock=lambda: start + timedelta(minutes=2),
        )
    assert not path.exists()


def test_orchestrator_rejects_same_database_name_on_another_host(tmp_path):
    source = DatabaseIdentity("primary.db.internal", "controlador")
    private_key = Ed25519PrivateKey.generate()
    with pytest.raises(BackupRestoreOrchestrationError, match="different host and database"):
        run_postgres_backup_restore_drill(
            source=source,
            restore_target=DatabaseIdentity("isolated-restore.internal", "controlador"),
            dump_adapter=FakeDump(),
            object_store=FakeObjectStore(),
            restore_adapter=FakeRestore(datetime.now(timezone.utc)),
            manifest_signer=FakeSigner(private_key),
            manifest_public_key=private_key.public_key(),
            manifest_path=tmp_path / "same-database.json",
            kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/kms-test",
            signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/signing-test",
        )


def test_orchestrator_emits_runtime_signed_attestation_after_restore(tmp_path):
    source = DatabaseIdentity("primary.db.internal", "controlador")
    target = DatabaseIdentity("isolated-restore.internal", "controlador_restore")
    start = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
    clock_values = iter((start, start + timedelta(minutes=8)))
    private_key = Ed25519PrivateKey.generate()
    manifest_path = tmp_path / "durability-manifest.json"
    runtime_path = tmp_path / "runtime-restore-proof.json"

    result = run_postgres_backup_restore_drill(
        source=source,
        restore_target=target,
        dump_adapter=FakeDump(),
        object_store=FakeObjectStore(),
        restore_adapter=FakeRestore(start + timedelta(minutes=7)),
        manifest_signer=FakeSigner(private_key),
        manifest_public_key=private_key.public_key(),
        manifest_path=manifest_path,
        kms_key_ref="arn:aws:kms:us-east-1:123456789012:key/kms-test",
        signing_key_ref="arn:aws:kms:us-east-1:123456789012:key/signing-test",
        clock=lambda: next(clock_values),
        runtime_attestation_path=runtime_path,
        runtime_signer_key_id="runtime-proof-key-v1",
        runtime_public_key=private_key.public_key(),
    )

    assert result["runtime_attestation_path"] == str(runtime_path)
    assert runtime_path.is_file()
    assert runtime_path.stat().st_mode & 0o777 == 0o600
    import json
    envelope = json.loads(runtime_path.read_text(encoding="utf-8"))
    verified = verify_backup_restore_attestation(
        envelope,
        trusted_public_keys={"runtime-proof-key-v1": private_key.public_key()},
        now=start + timedelta(minutes=9),
    )
    assert verified.source_database_id == "primary.db.internal/controlador"
    assert verified.restore_target_database_id == "isolated-restore.internal/controlador_restore"
    assert verified.schema_version == "4"  # durability manifest schema version, not DB migration version

