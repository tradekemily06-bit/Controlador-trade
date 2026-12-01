from __future__ import annotations

import base64
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class PostgresDurabilitySigningError(RuntimeError):
    """Raised when the external KMS signing boundary rejects backup evidence."""


def sign_postgres_durability_manifest_with_kms(
    *,
    source_dsn: str,
    restore_and_offsite_report: dict[str, Any],
    kms_key_id: str,
    manifest_path: str | Path,
    kms_client: Any | None = None,
    now: datetime | None = None,
    validity_days: int = 7,
) -> dict[str, Any]:
    """Sign complete restore+S3 evidence using an external AWS KMS Ed25519 key.

    The KMS private key never enters this process. Run this only in a dedicated
    backup-pipeline role, never in the application runtime.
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
    if restore_report.get("status") != "RESTORE_DRILL_PASSED" or offsite_report.get("status") != "OFFSITE_BACKUP_VERIFIED":
        raise PostgresDurabilitySigningError("raw restore and S3 publication receipts are required")
    if restore_report.get("restore_target_database") == database:
        raise PostgresDurabilitySigningError("restore target must be separate from source database")
    restore_host = restore_report.get("restore_target_host")
    if (
        restore_report.get("restore_target_isolated") is not True
        or not isinstance(restore_host, str)
        or not restore_host
        or restore_host == parsed.hostname
    ):
        raise PostgresDurabilitySigningError("restore target must be on a separate PostgreSQL host")

    digest = restore_and_offsite_report.get("backup_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PostgresDurabilitySigningError("backup checksum is invalid")
    if restore_report.get("backup_sha256") != digest:
        raise PostgresDurabilitySigningError("restore-tested backup checksum is missing or inconsistent")
    if offsite_report.get("backup_sha256") != digest:
        raise PostgresDurabilitySigningError("off-site backup checksum does not match restore-tested archive")
    if (
        not isinstance(offsite_report.get("object_ref"), str)
        or not offsite_report["object_ref"].startswith("s3://")
        or "?versionId=" not in offsite_report["object_ref"]
        or offsite_report.get("offsite_verified") is not True
        or offsite_report.get("kms_encryption_verified") is not True
        or offsite_report.get("immutable_retention_verified") is not True
    ):
        raise PostgresDurabilitySigningError("versioned immutable S3 publication evidence is missing")
    kms_key_ref = offsite_report.get("kms_key_ref")
    if not isinstance(kms_key_ref, str) or not kms_key_ref.startswith("arn:"):
        raise PostgresDurabilitySigningError("S3 KMS key reference is missing")

    if isinstance(validity_days, bool) or not isinstance(validity_days, int) or not 1 <= validity_days <= 31:
        raise ValueError("validity_days must be between 1 and 31")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    current = current.astimezone(timezone.utc)
    issued = current.isoformat()
    expires = (current + timedelta(days=validity_days)).isoformat()
    payload = {
        "schema_version": 1,
        "provider": "POSTGRESQL",
        "database_host": parsed.hostname,
        "database_name": database,
        "restore_target_database": restore_report.get("restore_target_database"),
        "restore_target_host": restore_report.get("restore_target_host"),
        "backup_sha256": digest,
        "offsite_object_ref": offsite_report["object_ref"],
        "kms_key_ref": kms_key_ref,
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
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    if len(canonical) > 4096:
        raise PostgresDurabilitySigningError("canonical evidence exceeds AWS KMS raw Ed25519 message limit")

    if not isinstance(kms_key_id, str) or not kms_key_id.strip():
        raise ValueError("AWS KMS signing key ID or ARN is required")
    if kms_client is None:
        try:
            import boto3
        except ImportError as exc:
            raise PostgresDurabilitySigningError("boto3 is required for external KMS signing") from exc
        kms_client = boto3.client("kms")

    try:
        metadata = kms_client.describe_key(KeyId=kms_key_id)["KeyMetadata"]
        if (
            metadata.get("KeySpec") != "ECC_NIST_EDWARDS25519"
            or metadata.get("KeyUsage") != "SIGN_VERIFY"
            or metadata.get("Enabled") is not True
        ):
            raise PostgresDurabilitySigningError("KMS key must be enabled Ed25519 SIGN_VERIFY")
        public_response = kms_client.get_public_key(KeyId=kms_key_id)
        public_der = public_response["PublicKey"]
        public_key = serialization.load_der_public_key(public_der)
        if not isinstance(public_key, Ed25519PublicKey):
            raise PostgresDurabilitySigningError("KMS public key is not Ed25519")
        signature_response = kms_client.sign(
            KeyId=kms_key_id,
            Message=canonical,
            MessageType="RAW",
            SigningAlgorithm="ED25519_SHA_512",
        )
        signature = signature_response["Signature"]
        public_key.verify(signature, canonical)
    except PostgresDurabilitySigningError:
        raise
    except Exception as exc:
        raise PostgresDurabilitySigningError(f"AWS KMS signing failed ({type(exc).__name__})") from exc

    manifest = dict(payload)
    manifest["signature"] = base64.b64encode(signature).decode("ascii")
    output = Path(manifest_path).expanduser()
    if output.parent.is_symlink() or not output.parent.is_dir():
        raise PostgresDurabilitySigningError("manifest parent directory must exist and must not be a symlink")
    if output.is_symlink() or output.exists():
        raise PostgresDurabilitySigningError("manifest destination already exists or is unsafe")
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(output, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            output.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    raw_public_key = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return {
        "status": "DURABILITY_MANIFEST_SIGNED",
        "manifest_path": str(output),
        "public_key_b64": base64.b64encode(raw_public_key).decode("ascii"),
        "signature_algorithm": "AWS_KMS_ED25519_SHA_512",
        "kms_signing_key_ref": kms_key_id,
        "issued_at": issued,
        "expires_at": expires,
        "production_durable_claim_trusted": True,
    }
