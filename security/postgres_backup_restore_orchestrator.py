"""Fail-closed orchestration for PostgreSQL backup/restore drills.

This module coordinates already-approved infrastructure adapters. It does not
provision AWS, create credentials, or treat adapter self-reports as sufficient:
the object-store adapter must return metadata read back from the provider, and
the restore adapter must return evidence from the isolated target. The final
manifest is signed externally and re-verified with the existing verifier before
it is made visible to the runtime.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from security.postgres_durability_attestation import (
    verify_postgres_durability_attestation,
)
from security.backup_restore_attestation import (
    create_backup_restore_attestation_from_durability_manifest,
    verify_backup_restore_attestation,
)


class BackupRestoreOrchestrationError(RuntimeError):
    """Raised when any backup, immutable-storage, restore, or proof step fails."""


@dataclass(frozen=True)
class DatabaseIdentity:
    host: str
    database: str

    def validate(self, field: str) -> None:
        if (
            not isinstance(self.host, str) or not self.host.strip()
            or not isinstance(self.database, str) or not self.database.strip()
        ):
            raise BackupRestoreOrchestrationError(f"{field} database identity is incomplete")


@dataclass(frozen=True)
class BackupArtifact:
    path: Path
    size: int
    sha256: str


@dataclass(frozen=True)
class DatabaseSecurityEvidence:
    system_identifier: str
    security_inventory_sha256: str


@dataclass(frozen=True)
class StoredBackupEvidence:
    object_ref: str
    kms_key_ref: str
    backup_sha256: str
    offsite_verified: bool
    immutable_retention_verified: bool
    kms_encryption_verified: bool
    object_lock_mode: str
    retention_until: datetime


@dataclass(frozen=True)
class IsolatedRestoreEvidence:
    target: DatabaseIdentity
    completed_at: datetime
    pg_restore_verified: bool
    integrity_verified: bool
    isolated_restore_verified: bool
    schema_version: str
    source_system_identifier: str
    restore_system_identifier: str
    source_security_inventory_sha256: str
    restored_security_inventory_sha256: str


class PostgreSQLDumpAdapter(Protocol):
    def dump(self, source: DatabaseIdentity, destination: Path) -> None: ...


class ImmutableObjectStoreAdapter(Protocol):
    def upload_and_verify(
        self, artifact: BackupArtifact, *, kms_key_ref: str, retain_until: datetime
    ) -> StoredBackupEvidence: ...


class IsolatedRestoreAdapter(Protocol):
    def capture_source_evidence(self, source: DatabaseIdentity) -> DatabaseSecurityEvidence: ...

    def restore_and_verify(
        self,
        object_ref: str,
        target: DatabaseIdentity,
        expected_sha256: str,
        *,
        source_evidence: DatabaseSecurityEvidence,
    ) -> IsolatedRestoreEvidence: ...


class ManifestSigner(Protocol):
    def sign_ed25519(self, canonical_payload: bytes) -> str:
        """Return a base64-encoded Ed25519 signature; private key stays external."""


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ARN = re.compile(r"^arn:[^\s]+$")


def _utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise BackupRestoreOrchestrationError(f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _versioned_s3_object(reference: str) -> None:
    try:
        parsed = urlsplit(reference)
        versions = parse_qs(parsed.query, keep_blank_values=True).get("versionId", [])
    except Exception as exc:
        raise BackupRestoreOrchestrationError("object-store reference is malformed") from exc
    if (
        parsed.scheme != "s3" or not parsed.netloc or not parsed.path.lstrip("/")
        or len(versions) != 1 or not versions[0] or versions[0] == "null"
    ):
        raise BackupRestoreOrchestrationError(
            "backup must be an exact, non-null S3 object version"
        )


def _atomic_write_manifest(path: Path, manifest: dict[str, object]) -> None:
    if path.exists() and path.is_symlink():
        raise BackupRestoreOrchestrationError("manifest destination must not be a symlink")
    parent = path.parent
    if not parent.is_dir():
        raise BackupRestoreOrchestrationError("manifest destination directory must exist")
    encoded = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        + "\n"
    ).encode("utf-8")
    fd, temporary_name = tempfile.mkstemp(prefix=".durability-manifest-", dir=parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            raise


def run_postgres_backup_restore_drill(
    *,
    source: DatabaseIdentity,
    restore_target: DatabaseIdentity,
    dump_adapter: PostgreSQLDumpAdapter,
    object_store: ImmutableObjectStoreAdapter,
    restore_adapter: IsolatedRestoreAdapter,
    manifest_signer: ManifestSigner,
    manifest_public_key: Ed25519PublicKey,
    manifest_path: str | Path,
    kms_key_ref: str,
    signing_key_ref: str,
    clock: Callable[[], datetime] | None = None,
    retention_days: int = 35,
    runtime_attestation_path: str | Path | None = None,
    runtime_signer_key_id: str | None = None,
    runtime_public_key: Ed25519PublicKey | None = None,
) -> dict[str, object]:
    """Run dump -> immutable upload/read-back -> isolated restore -> signed manifest.

    All infrastructure operations are injected so the same coordinator can use
    the deployment's approved PostgreSQL, S3/Object Lock, KMS and isolated
    restore adapters. No success flag is accepted until the corresponding
    operation returns and its evidence is checked. The existing durability
    verifier is run against the final file before this function returns.
    """
    source.validate("source")
    restore_target.validate("restore target")
    if (
        source == restore_target
        or source.host == restore_target.host
        or source.database == restore_target.database
    ):
        raise BackupRestoreOrchestrationError(
            "restore target must use a different host and database from the source"
        )
    if not isinstance(manifest_public_key, Ed25519PublicKey):
        raise BackupRestoreOrchestrationError("trusted Ed25519 manifest public key is required")
    if not isinstance(kms_key_ref, str) or not _ARN.fullmatch(kms_key_ref):
        raise BackupRestoreOrchestrationError("a trusted KMS key ARN is required")
    if not isinstance(signing_key_ref, str) or not _ARN.fullmatch(signing_key_ref):
        raise BackupRestoreOrchestrationError("a trusted manifest signing key ARN is required")
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 31:
        raise BackupRestoreOrchestrationError("immutable backup retention must be at least 31 days")

    read_clock = clock or (lambda: datetime.now(timezone.utc))
    started_at = _utc(read_clock(), "orchestration clock")
    try:
        source_evidence = restore_adapter.capture_source_evidence(source)
    except Exception as exc:
        raise BackupRestoreOrchestrationError("source PostgreSQL security inventory could not be captured before backup") from exc
    if (
        not isinstance(source_evidence, DatabaseSecurityEvidence)
        or not isinstance(source_evidence.system_identifier, str)
        or not source_evidence.system_identifier.isdigit()
        or int(source_evidence.system_identifier) <= 0
        or not isinstance(source_evidence.security_inventory_sha256, str)
        or not _SHA256.fullmatch(source_evidence.security_inventory_sha256)
    ):
        raise BackupRestoreOrchestrationError("source PostgreSQL cluster/security inventory evidence is invalid")
    retain_until = started_at + timedelta(days=retention_days)
    destination = Path(manifest_path)

    fd, dump_name = tempfile.mkstemp(prefix="controlador-postgres-backup-", suffix=".dump")
    os.close(fd)
    dump_path = Path(dump_name)
    try:
        os.chmod(dump_path, 0o600)
        dump_adapter.dump(source, dump_path)
        if dump_path.is_symlink() or not dump_path.is_file():
            raise BackupRestoreOrchestrationError("pg_dump did not produce a safe regular artifact")
        size, checksum = _sha256_file(dump_path)
        if size <= 0 or not _SHA256.fullmatch(checksum):
            raise BackupRestoreOrchestrationError("pg_dump artifact is empty or invalid")
        artifact = BackupArtifact(path=dump_path, size=size, sha256=checksum)

        stored = object_store.upload_and_verify(
            artifact, kms_key_ref=kms_key_ref, retain_until=retain_until
        )
        _versioned_s3_object(stored.object_ref)
        if stored.kms_key_ref != kms_key_ref:
            raise BackupRestoreOrchestrationError("uploaded object uses an unexpected KMS key")
        if stored.backup_sha256 != checksum:
            raise BackupRestoreOrchestrationError("uploaded object checksum differs from pg_dump")
        if (
            stored.offsite_verified is not True
            or stored.immutable_retention_verified is not True
            or stored.kms_encryption_verified is not True
            or stored.object_lock_mode != "COMPLIANCE"
            or _utc(stored.retention_until, "object retention") < retain_until
        ):
            raise BackupRestoreOrchestrationError(
                "provider read-back did not prove offsite COMPLIANCE retention and KMS encryption"
            )

        restored = restore_adapter.restore_and_verify(
            stored.object_ref,
            restore_target,
            checksum,
            source_evidence=source_evidence,
        )
        restored.target.validate("restored target")
        if restored.target != restore_target:
            raise BackupRestoreOrchestrationError("restore adapter returned a different target")
        completed_at = _utc(restored.completed_at, "restore completion")
        issued_at = _utc(read_clock(), "manifest issuance clock")
        if completed_at > issued_at:
            raise BackupRestoreOrchestrationError("restore completion cannot be after manifest issuance")
        expires_at = issued_at + timedelta(days=7)
        if (
            restored.pg_restore_verified is not True
            or restored.integrity_verified is not True
            or restored.isolated_restore_verified is not True
            or not isinstance(restored.schema_version, str)
            or not restored.schema_version.strip()
        ):
            raise BackupRestoreOrchestrationError(
                "isolated restore adapter did not prove restore and integrity checks"
            )
        for field in ("source_system_identifier", "restore_system_identifier"):
            value = getattr(restored, field, None)
            if (
                not isinstance(value, str)
                or not value.isdigit()
                or int(value) <= 0
            ):
                raise BackupRestoreOrchestrationError("source/restore PostgreSQL cluster identity evidence is missing or invalid")
        if restored.source_system_identifier == restored.restore_system_identifier:
            raise BackupRestoreOrchestrationError("isolated restore belongs to the source PostgreSQL cluster")
        for field in ("source_security_inventory_sha256", "restored_security_inventory_sha256"):
            value = getattr(restored, field, None)
            if not isinstance(value, str) or not _SHA256.fullmatch(value):
                raise BackupRestoreOrchestrationError("source/restore RLS security inventory digest is missing or invalid")
        if restored.source_security_inventory_sha256 != restored.restored_security_inventory_sha256:
            raise BackupRestoreOrchestrationError("restored RLS/security-policy inventory differs from source")

        payload: dict[str, object] = {
            "schema_version": 4,
            "provider": "POSTGRESQL",
            "signing_key_ref": signing_key_ref,
            "database_host": source.host,
            "database_name": source.database,
            "pg_dump_verified": True,
            "pg_restore_verified": True,
            "integrity_verified": True,
            "offsite_verified": True,
            "immutable_retention_verified": True,
            "kms_encryption_verified": True,
            "isolated_restore_verified": True,
            "restore_target_host": restore_target.host,
            "restore_target_database": restore_target.database,
            "restore_completed_at": completed_at.isoformat(),
            "offsite_object_ref": stored.object_ref,
            "kms_key_ref": kms_key_ref,
            "backup_size": size,
            "backup_sha256": checksum,
            "source_system_identifier": restored.source_system_identifier,
            "restore_system_identifier": restored.restore_system_identifier,
            "source_security_inventory_sha256": restored.source_security_inventory_sha256,
            "restored_security_inventory_sha256": restored.restored_security_inventory_sha256,
            "issued_at": issued_at.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        signature_text = manifest_signer.sign_ed25519(canonical)
        try:
            signature = base64.b64decode(signature_text, validate=True)
            manifest_public_key.verify(signature, canonical)
        except Exception as exc:
            raise BackupRestoreOrchestrationError(
                "external signer returned a signature that does not match the trusted public key"
            ) from exc

        manifest = {**payload, "signature": signature_text}
        _atomic_write_manifest(destination, manifest)
        try:
            verified = verify_postgres_durability_attestation(
                destination,
                base64.b64encode(
                    manifest_public_key.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
                ).decode("ascii"),
                expected_host=source.host,
                expected_database=source.database,
                expected_signing_key_ref=signing_key_ref,
                now=issued_at,
            )
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        result: dict[str, object] = dict(verified)
        if runtime_attestation_path is not None or runtime_signer_key_id is not None:
            if runtime_attestation_path is None or not isinstance(runtime_signer_key_id, str) or not runtime_signer_key_id.strip():
                destination.unlink(missing_ok=True)
                raise BackupRestoreOrchestrationError(
                    "runtime attestation path and signer key ID must be configured together"
                )
            runtime_destination = Path(runtime_attestation_path)
            if runtime_destination.resolve() == destination.resolve():
                destination.unlink(missing_ok=True)
                raise BackupRestoreOrchestrationError(
                    "runtime attestation must be stored separately from the durability manifest"
                )
            trusted_runtime_key = runtime_public_key or manifest_public_key
            try:
                envelope = create_backup_restore_attestation_from_durability_manifest(
                    destination,
                    durability_public_key_b64=base64.b64encode(
                        manifest_public_key.public_bytes(
                            encoding=serialization.Encoding.Raw,
                            format=serialization.PublicFormat.Raw,
                        )
                    ).decode("ascii"),
                    expected_host=source.host,
                    expected_database=source.database,
                    expected_signing_key_ref=signing_key_ref,
                    signer_key_id=runtime_signer_key_id,
                    signer=manifest_signer,
                    trusted_public_key=trusted_runtime_key,
                    now=issued_at,
                )
                _atomic_write_manifest(runtime_destination, envelope)
                persisted = json.loads(runtime_destination.read_text(encoding="utf-8"))
                verified_runtime = verify_backup_restore_attestation(
                    persisted,
                    trusted_public_keys={runtime_signer_key_id: trusted_runtime_key},
                    now=issued_at,
                )
            except Exception:
                runtime_destination.unlink(missing_ok=True)
                destination.unlink(missing_ok=True)
                raise
            result["runtime_attestation_path"] = str(runtime_destination)
            result["runtime_attestation_id"] = verified_runtime.attestation_id
        return result
    except BackupRestoreOrchestrationError:
        raise
    except Exception as exc:
        raise BackupRestoreOrchestrationError("backup/restore drill failed closed") from exc
    finally:
        dump_path.unlink(missing_ok=True)
