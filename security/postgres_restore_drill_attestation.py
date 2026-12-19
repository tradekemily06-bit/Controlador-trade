from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class PostgresRestoreAttestationError(RuntimeError):
    """Raised when an isolated restore receipt cannot be authenticated."""


_RECEIPT_FIELDS = (
    "status", "provider", "source_host", "source_database", "backup_id", "backup_sha256", "backup_size",
    "source_table_count", "source_row_count", "restored_table_count", "restored_row_count",
    "source_inventory_sha256", "restored_inventory_sha256", "restore_target_database", "restore_target_host", "restore_target_isolated",
    "restore_completed_at", "source_system_identifier", "restore_system_identifier",
    "source_security_inventory_sha256", "restored_security_inventory_sha256",
)


def canonical_restore_receipt(report: dict[str, Any]) -> bytes:
    if not isinstance(report, dict):
        raise PostgresRestoreAttestationError("restore drill report is missing")
    payload = {field: report.get(field) for field in _RECEIPT_FIELDS}
    if payload["status"] != "RESTORE_DRILL_PASSED" or payload["provider"] != "POSTGRESQL" or not payload["source_host"] or not payload["source_database"]:
        raise PostgresRestoreAttestationError("restore drill did not complete successfully")
    if not isinstance(payload["backup_sha256"], str) or len(payload["backup_sha256"]) != 64:
        raise PostgresRestoreAttestationError("restore archive checksum is invalid")
    if isinstance(payload["backup_size"], bool) or not isinstance(payload["backup_size"], int) or payload["backup_size"] <= 0:
        raise PostgresRestoreAttestationError("restore archive size is invalid")
    if payload["restore_target_isolated"] is not True:
        raise PostgresRestoreAttestationError("restore target is not attested as isolated")
    for field in ("source_system_identifier", "restore_system_identifier"):
        value = payload[field]
        if (
            isinstance(value, bool)
            or not isinstance(value, (str, int))
            or not str(value).isdigit()
            or int(value) <= 0
        ):
            raise PostgresRestoreAttestationError(
                "PostgreSQL cluster identity evidence is missing or invalid"
            )
    if int(payload["source_system_identifier"]) == int(payload["restore_system_identifier"]):
        raise PostgresRestoreAttestationError(
            "restore target belongs to the source PostgreSQL cluster"
        )
    for field in ("source_security_inventory_sha256", "restored_security_inventory_sha256"):
        value = payload[field]
        if not isinstance(value, str) or len(value) != 64 or any(
            char not in "0123456789abcdef" for char in value
        ):
            raise PostgresRestoreAttestationError(
                "RLS and security-policy inventory evidence is missing or invalid"
            )
    if payload["source_security_inventory_sha256"] != payload["restored_security_inventory_sha256"]:
        raise PostgresRestoreAttestationError(
            "restored RLS and security-policy inventory differs from source"
        )
    completed_at = payload["restore_completed_at"]
    if not isinstance(completed_at, str) or not completed_at.strip():
        raise PostgresRestoreAttestationError("restore completion timestamp is missing")
    try:
        parsed_completed_at = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PostgresRestoreAttestationError("restore completion timestamp is invalid") from exc
    if parsed_completed_at.tzinfo is None or parsed_completed_at.utcoffset() is None:
        raise PostgresRestoreAttestationError("restore completion timestamp must include a timezone")
    for field in ("source_table_count", "source_row_count", "restored_table_count", "restored_row_count"):
        if isinstance(payload[field], bool) or not isinstance(payload[field], int) or payload[field] < 0:
            raise PostgresRestoreAttestationError("restore inventory evidence is invalid")
    for field in ("source_inventory_sha256", "restored_inventory_sha256"):
        value = payload[field]
        if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise PostgresRestoreAttestationError("restore inventory digest is invalid")
    if (
        payload["source_table_count"] != payload["restored_table_count"]
        or payload["source_row_count"] != payload["restored_row_count"]
        or payload["source_inventory_sha256"] != payload["restored_inventory_sha256"]
    ):
        raise PostgresRestoreAttestationError("restored table inventory does not match source")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sign_restore_drill_receipt_with_kms(
    report: dict[str, Any], *, kms_client: Any, kms_key_id: str, expected_key_arn: str
) -> dict[str, str]:
    if not isinstance(expected_key_arn, str) or not expected_key_arn.startswith("arn:"):
        raise PostgresRestoreAttestationError("expected restore-attestor key ARN is required")
    message = canonical_restore_receipt(report)
    try:
        metadata = kms_client.describe_key(KeyId=kms_key_id)["KeyMetadata"]
        if metadata.get("Arn") != expected_key_arn or metadata.get("KeySpec") != "ECC_NIST_EDWARDS25519" or metadata.get("KeyUsage") != "SIGN_VERIFY" or metadata.get("Enabled") is not True:
            raise PostgresRestoreAttestationError("restore-attestor KMS key identity or configuration is not authorized")
        signature = kms_client.sign(
            KeyId=expected_key_arn, Message=message, MessageType="RAW",
            SigningAlgorithm="ED25519_SHA_512",
        )["Signature"]
        public_der = kms_client.get_public_key(KeyId=expected_key_arn)["PublicKey"]
        public_key = serialization.load_der_public_key(public_der)
        if not isinstance(public_key, Ed25519PublicKey):
            raise PostgresRestoreAttestationError("restore-attestor public key is not Ed25519")
        public_key.verify(signature, message)
    except PostgresRestoreAttestationError:
        raise
    except Exception as exc:
        raise PostgresRestoreAttestationError(f"restore-drill attestation failed ({type(exc).__name__})") from exc
    return {
        "key_arn": expected_key_arn,
        "payload_sha256": hashlib.sha256(message).hexdigest(),
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }


def verify_restore_drill_receipt_with_kms(
    report: dict[str, Any], *, kms_client: Any, expected_key_arn: str
) -> None:
    receipt = report.get("attestation") if isinstance(report, dict) else None
    if not isinstance(receipt, dict) or receipt.get("key_arn") != expected_key_arn:
        raise PostgresRestoreAttestationError("restore-drill receipt is missing or uses an untrusted signer")
    message = canonical_restore_receipt(report)
    if receipt.get("payload_sha256") != hashlib.sha256(message).hexdigest():
        raise PostgresRestoreAttestationError("restore-drill receipt payload has changed")
    try:
        signature = base64.b64decode(receipt.get("signature_b64", ""), validate=True)
        metadata = kms_client.describe_key(KeyId=expected_key_arn)["KeyMetadata"]
        if metadata.get("Arn") != expected_key_arn or metadata.get("KeySpec") != "ECC_NIST_EDWARDS25519" or metadata.get("KeyUsage") != "SIGN_VERIFY" or metadata.get("Enabled") is not True:
            raise PostgresRestoreAttestationError("restore-attestor KMS key identity or configuration is not trusted")
        public_der = kms_client.get_public_key(KeyId=expected_key_arn)["PublicKey"]
        public_key = serialization.load_der_public_key(public_der)
        if not isinstance(public_key, Ed25519PublicKey):
            raise PostgresRestoreAttestationError("restore-attestor public key is not Ed25519")
        public_key.verify(signature, message)
    except PostgresRestoreAttestationError:
        raise
    except Exception as exc:
        raise PostgresRestoreAttestationError(f"restore-drill receipt signature is invalid ({type(exc).__name__})") from exc
