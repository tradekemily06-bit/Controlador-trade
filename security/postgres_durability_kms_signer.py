from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from security.postgres_restore_drill_attestation import (
    PostgresRestoreAttestationError,
    verify_restore_drill_receipt_with_kms,
)


class PostgresDurabilitySigningError(RuntimeError):
    """Raised when the external KMS signing boundary rejects backup evidence."""


def _verified_s3_object(offsite: dict[str, Any], s3: Any) -> tuple[str, str, str, int, str, str]:
    ref = offsite.get("object_ref")
    if not isinstance(ref, str):
        raise PostgresDurabilitySigningError("version-specific S3 object reference is missing")
    parsed = urlsplit(ref)
    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    bucket = parsed.netloc
    key = unquote(parsed.path.lstrip("/"))
    versions = query.get("versionId", [])
    if parsed.scheme != "s3" or not bucket or not key or len(versions) != 1 or not versions[0] or versions[0] == "null":
        raise PostgresDurabilitySigningError("S3 object reference must identify one immutable version")
    version_id = versions[0]
    try:
        head = s3.head_object(Bucket=bucket, Key=key, VersionId=version_id, ChecksumMode="ENABLED")
        retention = s3.get_object_retention(Bucket=bucket, Key=key, VersionId=version_id)
        retention_info = retention.get("Retention", {})
        body_response = s3.get_object(Bucket=bucket, Key=key, VersionId=version_id)
        body = body_response.get("Body")
        if body is None or not callable(getattr(body, "read", None)):
            raise PostgresDurabilitySigningError("S3 version read-back returned no readable body")
        digest = hashlib.sha256()
        size = 0
        try:
            while chunk := body.read(8 * 1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
    except PostgresDurabilitySigningError:
        raise
    except Exception as exc:
        raise PostgresDurabilitySigningError(f"independent S3 verification failed ({type(exc).__name__})") from exc

    if head.get("VersionId") != version_id:
        raise PostgresDurabilitySigningError("S3 returned a different object version")
    if head.get("ServerSideEncryption") != "aws:kms":
        raise PostgresDurabilitySigningError("S3 object is not encrypted with AWS KMS")
    kms_ref = head.get("SSEKMSKeyId")
    if not isinstance(kms_ref, str) or not kms_ref.startswith("arn:"):
        raise PostgresDurabilitySigningError("S3 object KMS key identity is unavailable")
    if head.get("ObjectLockMode") != "COMPLIANCE" or retention_info.get("Mode") != "COMPLIANCE":
        raise PostgresDurabilitySigningError("S3 object does not have COMPLIANCE retention")
    retain_until = retention_info.get("RetainUntilDate")
    if not isinstance(retain_until, datetime) or retain_until.tzinfo is None or retain_until <= datetime.now(timezone.utc):
        raise PostgresDurabilitySigningError("S3 object retention is missing or expired")
    if head.get("ContentLength") != size or size <= 0:
        raise PostgresDurabilitySigningError("S3 object size does not match its downloaded version")
    return bucket, key, version_id, size, digest.hexdigest(), kms_ref


def sign_postgres_durability_manifest_with_kms(
    *,
    source_dsn: str,
    restore_and_offsite_report: dict[str, Any],
    kms_key_id: str,
    expected_signing_key_arn: str,
    manifest_path: str | Path,
    s3_client: Any,
    expected_restore_attestor_key_arn: str,
    restore_attestor_kms_client: Any,
    kms_client: Any | None = None,
    now: datetime | None = None,
    validity_days: int = 7,
) -> dict[str, Any]:
    """Independently verify the exact S3 version, then sign with one pinned KMS key.

    The restore drill must carry a valid receipt signed by a separately pinned KMS
    identity. This signer independently verifies that receipt and the exact S3 version.
    """
    if not isinstance(restore_and_offsite_report, dict):
        raise PostgresDurabilitySigningError("backup evidence report is missing")
    required = (
        "pg_dump_verified", "pg_restore_verified", "integrity_verified",
        "isolated_restore_verified", "offsite_verified",
        "kms_encryption_verified", "immutable_retention_verified",
    )
    if any(restore_and_offsite_report.get(field) is not True for field in required):
        raise PostgresDurabilitySigningError("backup, restore, integrity or off-site evidence is incomplete")
    if restore_and_offsite_report.get("production_durable_claim_trusted") is not False:
        raise PostgresDurabilitySigningError("evidence report contains an unexpected durability claim")
    if restore_and_offsite_report.get("manifest_signed") is not False:
        raise PostgresDurabilitySigningError("evidence report must be unsigned before signing")

    parsed = urlsplit(source_dsn or "")
    query = parse_qs(parsed.query, keep_blank_values=True)
    database = unquote(parsed.path.lstrip("/"))
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not database:
        raise PostgresDurabilitySigningError("source database identity is invalid")
    if query.get("sslmode") != ["verify-full"]:
        raise PostgresDurabilitySigningError("source DSN must require sslmode=verify-full")
    restore_report = restore_and_offsite_report.get("restore_drill", {})
    offsite_report = restore_and_offsite_report.get("offsite_publication", {})
    if not isinstance(restore_report, dict) or not isinstance(offsite_report, dict):
        raise PostgresDurabilitySigningError("raw restore and S3 publication receipts are required")
    if restore_report.get("status") != "RESTORE_DRILL_PASSED" or offsite_report.get("status") != "OFFSITE_BACKUP_VERIFIED":
        raise PostgresDurabilitySigningError("raw restore and S3 publication receipts are required")
    if restore_attestor_kms_client is None or not isinstance(expected_restore_attestor_key_arn, str) or not expected_restore_attestor_key_arn.startswith("arn:"):
        raise PostgresDurabilitySigningError("separate trusted restore-attestor KMS identity is required")
    try:
        verify_restore_drill_receipt_with_kms(
            restore_report, kms_client=restore_attestor_kms_client,
            expected_key_arn=expected_restore_attestor_key_arn,
        )
    except PostgresRestoreAttestationError as exc:
        raise PostgresDurabilitySigningError(f"restore-drill receipt is not trusted ({exc})") from exc
    if restore_report.get("source_host") != parsed.hostname or restore_report.get("source_database") != database:
        raise PostgresDurabilitySigningError("authenticated restore receipt belongs to a different source database")
    if restore_report.get("restore_target_database") in (None, "", database):
        raise PostgresDurabilitySigningError("restore target must be a separate database")
    restore_host = restore_report.get("restore_target_host")
    if restore_report.get("restore_target_isolated") is not True or not isinstance(restore_host, str) or not restore_host or restore_host == parsed.hostname:
        raise PostgresDurabilitySigningError("restore target must be on a separate PostgreSQL host")
    source_cluster = restore_report.get("source_system_identifier")
    restore_cluster = restore_report.get("restore_system_identifier")
    for value in (source_cluster, restore_cluster):
        if (
            isinstance(value, bool)
            or not isinstance(value, (str, int))
            or not str(value).isdigit()
            or int(value) <= 0
        ):
            raise PostgresDurabilitySigningError(
                "restore cluster identity evidence is missing or invalid"
            )
    if int(source_cluster) == int(restore_cluster):
        raise PostgresDurabilitySigningError(
            "restore target belongs to the source PostgreSQL cluster"
        )
    source_security = restore_report.get("source_security_inventory_sha256")
    restored_security = restore_report.get("restored_security_inventory_sha256")
    if (
        not isinstance(source_security, str)
        or not re.fullmatch(r"[0-9a-f]{64}", source_security)
        or not isinstance(restored_security, str)
        or not re.fullmatch(r"[0-9a-f]{64}", restored_security)
        or source_security != restored_security
    ):
        raise PostgresDurabilitySigningError(
            "restored RLS and security-policy inventory is missing, invalid or mismatched"
        )

    digest = restore_and_offsite_report.get("backup_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PostgresDurabilitySigningError("backup checksum is invalid")
    if restore_report.get("backup_sha256") != digest or offsite_report.get("backup_sha256") != digest:
        raise PostgresDurabilitySigningError("restore-tested and off-site backup checksums do not match")

    if s3_client is None:
        raise PostgresDurabilitySigningError("independent S3 verification client is required")
    bucket, object_key, version_id, size, s3_digest, actual_data_key_ref = _verified_s3_object(offsite_report, s3_client)
    if s3_digest != digest:
        raise PostgresDurabilitySigningError("independently downloaded S3 version checksum differs from restore-tested archive")
    if offsite_report.get("kms_key_ref") != actual_data_key_ref:
        raise PostgresDurabilitySigningError("S3 object KMS key differs from the reported data-encryption key")

    if not isinstance(validity_days, int) or isinstance(validity_days, bool) or not 1 <= validity_days <= 31:
        raise ValueError("validity_days must be between 1 and 31")
    if not isinstance(kms_key_id, str) or not kms_key_id.strip():
        raise ValueError("AWS KMS signing key ID or ARN is required")
    if not isinstance(expected_signing_key_arn, str) or not expected_signing_key_arn.startswith("arn:"):
        raise ValueError("expected_signing_key_arn must be a full KMS key ARN")
    if kms_client is None:
        try:
            import boto3
        except ImportError as exc:
            raise PostgresDurabilitySigningError("boto3 is required for external KMS signing") from exc
        kms_client = boto3.client("kms")

    try:
        metadata = kms_client.describe_key(KeyId=kms_key_id)["KeyMetadata"]
        if (
            metadata.get("Arn") != expected_signing_key_arn
            or metadata.get("KeySpec") != "ECC_NIST_EDWARDS25519"
            or metadata.get("KeyUsage") != "SIGN_VERIFY"
            or metadata.get("Enabled") is not True
        ):
            raise PostgresDurabilitySigningError("KMS signing key identity or configuration is not authorized")
        public_response = kms_client.get_public_key(KeyId=expected_signing_key_arn)
        public_key = serialization.load_der_public_key(public_response["PublicKey"])
        if not isinstance(public_key, Ed25519PublicKey):
            raise PostgresDurabilitySigningError("KMS public key is not Ed25519")
    except PostgresDurabilitySigningError:
        raise
    except Exception as exc:
        raise PostgresDurabilitySigningError(f"AWS KMS key verification failed ({type(exc).__name__})") from exc

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    current = current.astimezone(timezone.utc)
    try:
        restore_completed = datetime.fromisoformat(
            restore_report["restore_completed_at"].replace("Z", "+00:00")
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise PostgresDurabilitySigningError(
            "restore completion timestamp is invalid"
        ) from exc
    if restore_completed.tzinfo is None or restore_completed.utcoffset() is None:
        raise PostgresDurabilitySigningError(
            "restore completion timestamp must include a timezone"
        )
    restore_completed = restore_completed.astimezone(timezone.utc)
    if restore_completed > current + timedelta(minutes=5):
        raise PostgresDurabilitySigningError(
            "restore completion timestamp is after manifest issuance"
        )
    if current - restore_completed > timedelta(days=31):
        raise PostgresDurabilitySigningError("restore completion evidence is stale")
    issued = current.isoformat()
    expires = (current + timedelta(days=validity_days)).isoformat()
    payload = {
        "schema_version": 4,
        "provider": "POSTGRESQL",
        "database_host": parsed.hostname,
        "database_name": database,
        "restore_target_database": restore_report["restore_target_database"],
        "restore_target_host": restore_host,
        "restore_completed_at": restore_report["restore_completed_at"],
        "source_system_identifier": str(int(source_cluster)),
        "restore_system_identifier": str(int(restore_cluster)),
        "source_security_inventory_sha256": source_security,
        "restored_security_inventory_sha256": restored_security,
        "backup_sha256": digest,
        "backup_size": size,
        "offsite_object_ref": f"s3://{bucket}/{object_key}?versionId={version_id}",
        "kms_key_ref": offsite_report["kms_key_ref"],
        "signing_key_ref": expected_signing_key_arn,
        "pg_dump_verified": True,
        "pg_restore_verified": True,
        "integrity_verified": True,
        "offsite_verified": True,
        "immutable_retention_verified": True,
        "kms_encryption_verified": True,
        "isolated_restore_verified": True,
        "issued_at": issued,
        "expires_at": expires,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(canonical) > 4096:
        raise PostgresDurabilitySigningError("canonical evidence exceeds AWS KMS raw Ed25519 message limit")
    try:
        signature_response = kms_client.sign(
            KeyId=expected_signing_key_arn,
            Message=canonical,
            MessageType="RAW",
            SigningAlgorithm="ED25519_SHA_512",
        )
        signature = signature_response["Signature"]
        public_key.verify(signature, canonical)
    except Exception as exc:
        raise PostgresDurabilitySigningError(f"AWS KMS signing failed ({type(exc).__name__})") from exc

    manifest = dict(payload)
    manifest["signature"] = base64.b64encode(signature).decode("ascii")
    output = Path(manifest_path).expanduser()
    if output.parent.is_symlink() or not output.parent.is_dir() or output.is_symlink() or output.exists():
        raise PostgresDurabilitySigningError("manifest destination already exists or is unsafe")
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        output.unlink(missing_ok=True)
        raise
    raw_public_key = public_key.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    return {
        "status": "DURABILITY_MANIFEST_SIGNED",
        "manifest_path": str(output),
        "public_key_b64": base64.b64encode(raw_public_key).decode("ascii"),
        "signature_algorithm": "AWS_KMS_ED25519_SHA_512",
        "kms_signing_key_ref": expected_signing_key_arn,
        "issued_at": issued,
        "expires_at": expires,
        "production_durable_claim_trusted": True,
    }
