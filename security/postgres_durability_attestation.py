from __future__ import annotations

import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


_REQUIRED_TRUE = (
    "pg_dump_verified",
    "pg_restore_verified",
    "integrity_verified",
    "offsite_verified",
    "immutable_retention_verified",
    "kms_encryption_verified",
    "isolated_restore_verified",
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_MANIFEST_BYTES = 64 * 1024


class PostgresDurabilityAttestationError(RuntimeError):
    """Raised when signed PostgreSQL backup/restore evidence is invalid."""


def _timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PostgresDurabilityAttestationError(f"{field} is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PostgresDurabilityAttestationError(f"{field} is invalid") from exc
    if parsed.tzinfo is None:
        raise PostgresDurabilityAttestationError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def verify_postgres_durability_attestation(
    manifest_path: str | Path,
    public_key_b64: str,
    *,
    expected_host: str,
    expected_database: str,
    expected_signing_key_ref: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify externally signed, fresh PostgreSQL backup/restore evidence.

    The signing key must be held by the controlled backup/restore pipeline.
    The application receives only the Ed25519 public key and signed manifest.
    """
    path = Path(manifest_path)
    if path.is_symlink() or not path.is_file():
        raise PostgresDurabilityAttestationError("durability evidence file is unavailable or unsafe")
    if path.stat().st_size <= 0 or path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise PostgresDurabilityAttestationError("durability evidence file size is invalid")
    if not isinstance(public_key_b64, str) or not public_key_b64.strip():
        raise PostgresDurabilityAttestationError("durability evidence public key is missing")
    try:
        public_key = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_key_b64, validate=True)
        )
    except Exception as exc:
        raise PostgresDurabilityAttestationError("durability evidence public key is invalid") from exc
    try:
        # Bound the actual read as well as the pre-read stat check. The file can
        # change between stat() and open(); read only one byte beyond the limit
        # so a replacement/growing file cannot trigger an unbounded allocation.
        with path.open("rb") as stream:
            manifest_bytes = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
            raise PostgresDurabilityAttestationError(
                "durability evidence file size is invalid"
            )
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except PostgresDurabilityAttestationError:
        raise
    except Exception as exc:
        raise PostgresDurabilityAttestationError("durability evidence manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise PostgresDurabilityAttestationError("durability evidence manifest must be an object")

    signature_text = manifest.get("signature")
    if not isinstance(signature_text, str) or not signature_text:
        raise PostgresDurabilityAttestationError("durability evidence signature is missing")
    signed_payload = {key: value for key, value in manifest.items() if key != "signature"}
    canonical = json.dumps(
        signed_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    try:
        signature = base64.b64decode(signature_text, validate=True)
        public_key.verify(signature, canonical)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise PostgresDurabilityAttestationError("durability evidence signature is invalid") from exc

    if manifest.get("schema_version") != 4 or manifest.get("provider") != "POSTGRESQL":
        raise PostgresDurabilityAttestationError("durability evidence format is unsupported")
    if not isinstance(expected_signing_key_ref, str) or not expected_signing_key_ref.startswith("arn:") or manifest.get("signing_key_ref") != expected_signing_key_ref:
        raise PostgresDurabilityAttestationError("durability evidence signing key is not the configured trusted key")
    if manifest.get("database_host") != expected_host:
        raise PostgresDurabilityAttestationError("durability evidence belongs to another database host")
    if manifest.get("database_name") != expected_database:
        raise PostgresDurabilityAttestationError("durability evidence belongs to another database")
    if any(manifest.get(field) is not True for field in _REQUIRED_TRUE):
        raise PostgresDurabilityAttestationError("backup/restore evidence is incomplete")
    if manifest.get("restore_target_database") in (None, "", expected_database):
        raise PostgresDurabilityAttestationError("restore drill must use a separate database")
    if manifest.get("restore_target_host") in (None, "", expected_host):
        raise PostgresDurabilityAttestationError("restore drill must use a separate PostgreSQL host")
    object_ref = manifest.get("offsite_object_ref")
    try:
        parsed_object = urlsplit(object_ref) if isinstance(object_ref, str) else None
        version_ids = parse_qs(parsed_object.query, keep_blank_values=True).get("versionId", []) if parsed_object else []
    except Exception as exc:
        raise PostgresDurabilityAttestationError("offsite backup object reference is invalid") from exc
    if not parsed_object or parsed_object.scheme != "s3" or not parsed_object.netloc or not parsed_object.path.lstrip("/") or len(version_ids) != 1 or not version_ids[0] or version_ids[0] == "null":
        raise PostgresDurabilityAttestationError("offsite backup reference must identify an exact S3 object version")
    if not isinstance(manifest.get("kms_key_ref"), str) or not manifest["kms_key_ref"].startswith("arn:"):

        raise PostgresDurabilityAttestationError("KMS key reference is missing or invalid")
    if isinstance(manifest.get("backup_size"), bool) or not isinstance(manifest.get("backup_size"), int) or manifest["backup_size"] <= 0:
        raise PostgresDurabilityAttestationError("backup size is invalid")
    if not isinstance(manifest.get("backup_sha256"), str) or not _SHA256.fullmatch(manifest["backup_sha256"]):
        raise PostgresDurabilityAttestationError("backup checksum is invalid")

    # Bind the signed proof to the exact PostgreSQL clusters and security catalog.
    source_cluster = manifest.get("source_system_identifier")
    restore_cluster = manifest.get("restore_system_identifier")
    for value in (source_cluster, restore_cluster):
        if (
            isinstance(value, bool)
            or not isinstance(value, (str, int))
            or not str(value).isdigit()
            or int(value) <= 0
        ):
            raise PostgresDurabilityAttestationError(
                "restore cluster identity evidence is missing or invalid"
            )
    if int(source_cluster) == int(restore_cluster):
        raise PostgresDurabilityAttestationError(
            "restore target belongs to the source PostgreSQL cluster"
        )
    source_security = manifest.get("source_security_inventory_sha256")
    restored_security = manifest.get("restored_security_inventory_sha256")
    if (
        not isinstance(source_security, str)
        or not _SHA256.fullmatch(source_security)
        or not isinstance(restored_security, str)
        or not _SHA256.fullmatch(restored_security)
    ):
        raise PostgresDurabilityAttestationError(
            "RLS and security-policy inventory evidence is missing or invalid"
        )
    if source_security != restored_security:
        raise PostgresDurabilityAttestationError(
            "restored RLS and security-policy inventory differs from source"
        )

    if now is not None and (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        raise PostgresDurabilityAttestationError(
            "verification clock must be timezone-aware"
        )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    issued = _timestamp(manifest.get("issued_at"), "issued_at")
    expires = _timestamp(manifest.get("expires_at"), "expires_at")
    restore_completed = _timestamp(manifest.get("restore_completed_at"), "restore_completed_at")
    if issued > current + timedelta(minutes=5):
        raise PostgresDurabilityAttestationError("durability evidence is not yet valid")
    if restore_completed > issued + timedelta(minutes=5):
        raise PostgresDurabilityAttestationError("restore completion is after durability manifest issuance")
    if restore_completed < issued - timedelta(days=31):
        raise PostgresDurabilityAttestationError("restore completion evidence is stale")
    if expires <= current or expires <= issued or expires - issued > timedelta(days=31):
        raise PostgresDurabilityAttestationError("durability evidence is expired or has excessive validity")
    if current - issued > timedelta(days=31):
        raise PostgresDurabilityAttestationError("durability evidence is stale")

    return {
        "verified": True,
        "provider": "POSTGRESQL_SIGNED_BACKUP_RESTORE",
        "database_host": expected_host,
        "database_name": expected_database,
        "backup_sha256": manifest["backup_sha256"],
        "backup_size": manifest["backup_size"],
        "source_system_identifier": str(int(source_cluster)),
        "restore_system_identifier": str(int(restore_cluster)),
        "security_inventory_sha256": source_security,
        "offsite_object_ref": manifest["offsite_object_ref"],
        "kms_key_ref": manifest["kms_key_ref"],
        "issued_at": issued.isoformat(),
        "expires_at": expires.isoformat(),
        "restore_completed_at": restore_completed.isoformat(),
        "manifest_sha256": hashlib.sha256(canonical).hexdigest(),
        "manifest_file_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "production_durable_claim_trusted": True,
    }
