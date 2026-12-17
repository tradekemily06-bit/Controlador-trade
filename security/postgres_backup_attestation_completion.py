from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from security.postgres_durability_attestation import (
    PostgresDurabilityAttestationError,
    verify_postgres_durability_attestation,
)


class PostgresBackupCompletionError(RuntimeError):
    """Raised when signed backup evidence cannot complete its leased run."""


class PostgresBackupLeaseNoLongerCurrent(PostgresBackupCompletionError):
    """Raised when the database rejects a stale lease token or fencing value."""


class PostgresBackupAttestationCompletionService:
    """Verify a signed durability manifest and request verifier-only DB completion.

    This service performs no backup, S3 upload, restore, KMS signing, or policy
    configuration. Those actions belong to the isolated backup pipeline and its
    independent KMS signer. The database enforces the separate verifier role,
    current lease, token digest, and fencing token in complete_backup_run().
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        durability_public_key_b64: str,
        expected_host: str,
        expected_database: str,
        expected_signing_key_ref: str,
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise ValueError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "backup_control_attestation_completion_allowed", False) is not True:
            raise ValueError("dedicated backup attestation verifier authority is required")
        if not isinstance(expected_host, str) or not expected_host.strip():
            raise ValueError("expected PostgreSQL host is required")
        if not isinstance(expected_database, str) or not expected_database.strip():
            raise ValueError("expected PostgreSQL database is required")
        if not isinstance(expected_signing_key_ref, str) or not expected_signing_key_ref.startswith("arn:"):
            raise ValueError("trusted durability signing key ARN is required")
        self._connection_factory = connection_factory
        self._public_key = durability_public_key_b64
        self._expected_host = expected_host
        self._expected_database = expected_database
        self._expected_signing_key_ref = expected_signing_key_ref

    def verify_and_complete(
        self,
        *,
        run_id: UUID | str,
        lease_token: bytes,
        fencing_token: int,
        manifest_path: str | Path,
        attestation_ref: str | None = None,
    ) -> dict[str, Any]:
        try:
            normalized_run_id = str(UUID(str(run_id)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("backup run identifier must be a UUID") from exc
        if not isinstance(lease_token, (bytes, bytearray)) or len(lease_token) != 32:
            raise ValueError("backup lease token must contain exactly 32 bytes")
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token <= 0:
            raise ValueError("backup fencing token must be a positive integer")

        try:
            evidence = verify_postgres_durability_attestation(
                manifest_path,
                self._public_key,
                expected_host=self._expected_host,
                expected_database=self._expected_database,
                expected_signing_key_ref=self._expected_signing_key_ref,
            )
        except PostgresDurabilityAttestationError as exc:
            raise PostgresBackupCompletionError(
                f"signed backup/restore evidence was rejected ({type(exc).__name__})"
            ) from exc

        if evidence.get("verified") is not True or evidence.get("production_durable_claim_trusted") is not True:
            raise PostgresBackupCompletionError("signed backup evidence is not trusted")

        object_ref = evidence.get("offsite_object_ref")
        try:
            parsed = urlsplit(object_ref) if isinstance(object_ref, str) else None
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True) if parsed else {}
            versions = query.get("versionId", [])
        except Exception as exc:
            raise PostgresBackupCompletionError("signed S3 object version reference is invalid") from exc
        if (
            parsed is None
            or parsed.scheme != "s3"
            or not parsed.netloc
            or not parsed.path.lstrip("/")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or set(query) != {"versionId"}
            or len(versions) != 1
            or not versions[0]
            or versions[0] == "null"
        ):
            raise PostgresBackupCompletionError("signed evidence must identify one immutable S3 object version")

        manifest_digest = evidence.get("manifest_sha256")
        manifest_file_digest = evidence.get("manifest_file_sha256")
        backup_digest = evidence.get("backup_sha256")
        if (
            not isinstance(manifest_digest, str)
            or len(manifest_digest) != 64
            or any(char not in "0123456789abcdef" for char in manifest_digest)
            or not isinstance(manifest_file_digest, str)
            or len(manifest_file_digest) != 64
            or any(char not in "0123456789abcdef" for char in manifest_file_digest)
            or not isinstance(backup_digest, str)
            or len(backup_digest) != 64
            or any(char not in "0123456789abcdef" for char in backup_digest)
        ):
            raise PostgresBackupCompletionError("signed manifest or backup checksum is invalid")

        if attestation_ref is None:
            attestation_reference = f"postgres-durability-manifest:{manifest_digest}"
        else:
            try:
                reference = urlsplit(attestation_ref)
                reference_parts = reference.path.lstrip("/").split("/")
            except Exception as exc:
                raise PostgresBackupCompletionError("durable manifest object reference is invalid") from exc
            if (
                not isinstance(attestation_ref, str)
                or len(attestation_ref) > 200
                or reference.scheme != "s3"
                or not reference.netloc
                or reference.username is not None
                or reference.password is not None
                or reference.query
                or reference.fragment
                or reference_parts != [
                    "attestations",
                    normalized_run_id,
                    f"{manifest_file_digest}.json",
                ]
            ):
                raise PostgresBackupCompletionError(
                    "durable manifest reference must be content-addressed to this run and signed file"
                )
            attestation_reference = attestation_ref
        connection = None
        cursor = None
        try:
            connection = self._connection_factory()
            cursor = connection.cursor()
            cursor.execute("SET ROLE controlador_backup_attestation_verifier")
            cursor.execute(
                """
                SELECT backup_control.complete_backup_run(
                    %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    normalized_run_id,
                    bytes(lease_token),
                    fencing_token,
                    backup_digest,
                    object_ref,
                    versions[0],
                    manifest_digest,
                    attestation_reference,
                ),
            )
            completed = cursor.fetchone()
            if not completed or completed[0] is not True:
                connection.rollback()
                raise PostgresBackupLeaseNoLongerCurrent(
                    "backup completion was rejected because the lease is stale or no longer running"
                )
            connection.commit()
        except PostgresBackupCompletionError:
            raise
        except Exception as exc:
            if connection is not None:
                connection.rollback()
            raise PostgresBackupCompletionError(
                f"backup completion transaction failed ({type(exc).__name__})"
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            if connection is not None:
                connection.close()

        return {
            "status": "COMPLETED",
            "run_id": normalized_run_id,
            "backup_sha256": backup_digest,
            "object_ref": object_ref,
            "object_version": versions[0],
            "restore_evidence_sha256": manifest_digest,
            "attestation_ref": attestation_reference,
            "lease_token_returned": False,
        }
