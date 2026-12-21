from __future__ import annotations

import hashlib
import tempfile
from datetime import datetime, timezone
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
        s3_client: Any | None = None,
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
        self._s3_client = s3_client

    def verify_and_complete(
        self,
        *,
        run_id: UUID | str,
        lease_token: bytes,
        fencing_token: int,
        manifest_path: str | Path,
        attestation_ref: str | None = None,
        attestation_object_version: str | None = None,
    ) -> dict[str, Any]:
        try:
            normalized_run_id = str(UUID(str(run_id)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("backup run identifier must be a UUID") from exc
        if not isinstance(lease_token, (bytes, bytearray)) or len(lease_token) != 32:
            raise ValueError("backup lease token must contain exactly 32 bytes")
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token <= 0:
            raise ValueError("backup fencing token must be a positive integer")

        manifest_to_verify: str | Path = manifest_path
        manifest_s3_version_id: str | None = None
        expected_file_digest: str | None = None
        manifest_s3_kms_key_id: str | None = None
        manifest_retention_until: datetime | None = None
        if attestation_ref is not None:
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
                or len(reference_parts) != 3
                or reference_parts[0] != "attestations"
                or reference_parts[1] != normalized_run_id
                or not reference_parts[2].endswith(".json")
            ):
                raise PostgresBackupCompletionError(
                    "durable manifest reference must be content-addressed to this run"
                )
            expected_file_digest = reference_parts[2][:-5]
            if (
                len(expected_file_digest) != 64
                or any(char not in "0123456789abcdef" for char in expected_file_digest)
            ):
                raise PostgresBackupCompletionError("durable manifest reference digest is invalid")
            if (
                not isinstance(attestation_object_version, str)
                or not attestation_object_version
                or len(attestation_object_version) > 512
                or any(char.isspace() for char in attestation_object_version)
                or attestation_object_version == "null"
            ):
                raise PostgresBackupCompletionError("exact S3 manifest version identifier is required")
            if self._s3_client is None:
                raise PostgresBackupCompletionError("independent S3 read-back client is required for durable manifest verification")
            bucket = reference.netloc
            object_key = "/".join(reference_parts)
            if attestation_object_version is not None and (
                not isinstance(attestation_object_version, str)
                or not attestation_object_version
                or len(attestation_object_version) > 512
                or any(char.isspace() for char in attestation_object_version)
                or attestation_object_version == "null"
            ):
                raise PostgresBackupCompletionError("exact S3 manifest version identifier is invalid")
            try:
                head_args = {"Bucket": bucket, "Key": object_key}
                if attestation_object_version is not None:
                    head_args["VersionId"] = attestation_object_version
                head = self._s3_client.head_object(**head_args)
                manifest_s3_version_id = head.get("VersionId")
                retention_until = head.get("ObjectLockRetainUntilDate")
                now = datetime.now(timezone.utc)
                if (
                    not isinstance(manifest_s3_version_id, str)
                    or not manifest_s3_version_id
                    or (attestation_object_version is not None and manifest_s3_version_id != attestation_object_version)
                    or manifest_s3_version_id == "null"
                    or not isinstance(head.get("ContentLength"), int)
                    or head["ContentLength"] <= 0
                    or head["ContentLength"] > 64 * 1024
                    or head.get("ServerSideEncryption") != "aws:kms"
                    or not head.get("SSEKMSKeyId")
                    or head.get("ObjectLockMode") != "COMPLIANCE"
                    or not isinstance(retention_until, datetime)
                    or retention_until.tzinfo is None
                    or retention_until.astimezone(timezone.utc) <= now
                    or head.get("Metadata", {}).get("manifest-sha256") != expected_file_digest
                ):
                    raise PostgresBackupCompletionError(
                        "S3 manifest metadata, KMS encryption, or COMPLIANCE retention is invalid"
                    )
                manifest_s3_kms_key_id = head.get("SSEKMSKeyId")
                manifest_retention_until = retention_until.astimezone(timezone.utc)
                downloaded = self._s3_client.get_object(
                    Bucket=bucket,
                    Key=object_key,
                    VersionId=manifest_s3_version_id,
                )
                body = downloaded["Body"]
                try:
                    manifest_bytes = body.read(64 * 1024 + 1)
                finally:
                    body.close()
                if (
                    downloaded.get("VersionId", manifest_s3_version_id) != manifest_s3_version_id
                    or len(manifest_bytes) != head["ContentLength"]
                    or len(manifest_bytes) > 64 * 1024
                    or hashlib.sha256(manifest_bytes).hexdigest() != expected_file_digest
                ):
                    raise PostgresBackupCompletionError(
                        "S3 exact-version manifest read-back checksum verification failed"
                    )
                with tempfile.TemporaryDirectory(prefix="controlador-backup-attestation-") as directory:
                    temp_manifest = Path(directory) / "manifest.json"
                    temp_manifest.write_bytes(manifest_bytes)
                    evidence = verify_postgres_durability_attestation(
                        temp_manifest,
                        self._public_key,
                        expected_host=self._expected_host,
                        expected_database=self._expected_database,
                        expected_signing_key_ref=self._expected_signing_key_ref,
                    )
            except PostgresBackupCompletionError:
                raise
            except Exception as exc:
                raise PostgresBackupCompletionError(
                    f"independent S3 manifest verification failed ({type(exc).__name__})"
                ) from exc
        else:
            try:
                evidence = verify_postgres_durability_attestation(
                    manifest_to_verify,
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
        if (
            manifest_s3_kms_key_id is not None
            and manifest_s3_kms_key_id != evidence.get("kms_key_ref")
        ):
            raise PostgresBackupCompletionError(
                "immutable manifest S3 encryption key differs from the signed backup evidence"
            )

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
        if attestation_ref is not None:
            try:
                backup_head = self._s3_client.head_object(
                    Bucket=parsed.netloc,
                    Key=parsed.path.lstrip("/"),
                    VersionId=versions[0],
                )
            except Exception as exc:
                raise PostgresBackupCompletionError(
                    f"signed backup object version could not be independently checked ({type(exc).__name__})"
                ) from exc
            backup_retention = backup_head.get("ObjectLockRetainUntilDate")
            if (
                backup_head.get("VersionId") != versions[0]
                or backup_head.get("ContentLength") != evidence.get("backup_size")
                or backup_head.get("ServerSideEncryption") != "aws:kms"
                or backup_head.get("SSEKMSKeyId") != evidence.get("kms_key_ref")
                or backup_head.get("ObjectLockMode") != "COMPLIANCE"
                or not isinstance(backup_retention, datetime)
                or backup_retention.tzinfo is None
                or backup_retention.astimezone(timezone.utc) <= datetime.now(timezone.utc)
                or backup_head.get("Metadata", {}).get("sha256") != evidence.get("backup_sha256")
                or manifest_retention_until is None
                or manifest_retention_until < backup_retention.astimezone(timezone.utc)
            ):
                raise PostgresBackupCompletionError(
                    "backup object version, checksum metadata, KMS encryption, or retention is invalid"
                )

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

        if expected_file_digest is not None and manifest_file_digest != expected_file_digest:
            raise PostgresBackupCompletionError("S3 manifest file digest differs from the verified signed manifest")
        attestation_reference = (
            attestation_ref
            if attestation_ref is not None
            else f"postgres-durability-manifest:{manifest_digest}"
        )
        connection = None
        cursor = None
        try:
            connection = self._connection_factory()
            cursor = connection.cursor()
            cursor.execute("SET ROLE controlador_backup_attestation_verifier")
            cursor.execute(
                """
                SELECT backup_control.complete_backup_run(
                    %s, %s, %s, %s, %s, %s, %s, %s, %s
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
                    manifest_s3_version_id,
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
            "manifest_s3_version_id": manifest_s3_version_id,
            "lease_token_returned": False,
        }
