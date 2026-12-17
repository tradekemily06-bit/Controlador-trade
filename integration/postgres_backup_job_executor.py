from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from threading import Event

from integration.postgres_offsite_backup_pipeline import (
    PostgresOffsiteBackupPipelineError,
    run_postgres_offsite_backup_pipeline,
)
from security.postgres_durability_kms_signer import sign_postgres_durability_manifest_with_kms


class PostgresBackupJobExecutorError(RuntimeError):
    """Raised when the backup, restore, publication, or signing stages fail."""


@dataclass(frozen=True)
class SignedBackupManifestArtifact:
    manifest_path: Path
    attestation_ref: str
    manifest_file_sha256: str
    s3_version_id: str

    def cleanup(self) -> None:
        self.manifest_path.unlink(missing_ok=True)


class PostgresOffsiteBackupJobExecutor:
    """Compose isolated restore, exact-version S3 publication, and KMS signing.

    This callable is designed for PostgresBackupWorker.execute_backup. It returns
    only a locally materialized signed-manifest path; the worker then delegates
    verification and database completion to the separate attestation service.
    """

    def __init__(
        self,
        drill_factory: Callable[[dict[str, Any]], Any],
        publisher_factory: Callable[[dict[str, Any]], Any],
        *,
        source_dsn: str,
        expected_signing_key_arn: str,
        manifest_path_factory: Callable[[str], str | Path],
        s3_client: Any,
        expected_restore_attestor_key_arn: str,
        restore_attestor_kms_client: Any,
        kms_client: Any,
    ) -> None:
        if not callable(drill_factory) or not callable(publisher_factory):
            raise TypeError("backup drill and publisher factories must be callable")
        if not callable(manifest_path_factory):
            raise TypeError("manifest_path_factory must be callable")
        if not isinstance(source_dsn, str) or not source_dsn:
            raise ValueError("source PostgreSQL DSN is required")
        if not isinstance(expected_signing_key_arn, str) or not expected_signing_key_arn.startswith("arn:"):
            raise ValueError("pinned durability signing key ARN is required")
        if not isinstance(expected_restore_attestor_key_arn, str) or not expected_restore_attestor_key_arn.startswith("arn:"):
            raise ValueError("pinned restore-attestor KMS key ARN is required")
        if s3_client is None or restore_attestor_kms_client is None or kms_client is None:
            raise ValueError("S3 and both independent KMS clients are required")
        self._drill_factory = drill_factory
        self._publisher_factory = publisher_factory
        self._source_dsn = source_dsn
        self._expected_signing_key_arn = expected_signing_key_arn
        self._manifest_path_factory = manifest_path_factory
        self._s3_client = s3_client
        self._expected_restore_attestor_key_arn = expected_restore_attestor_key_arn
        self._restore_attestor_kms_client = restore_attestor_kms_client
        self._kms_client = kms_client

    def __call__(self, job: dict[str, Any], cancellation_event: Event) -> Path:
        if not isinstance(job, dict) or not job.get("run_id"):
            raise ValueError("backup worker job context is invalid")
        if not isinstance(cancellation_event, Event):
            raise TypeError("cancellation_event must be a threading.Event")
        if cancellation_event.is_set():
            raise PostgresBackupJobExecutorError("backup lease was lost before execution")

        backup_id = str(job["run_id"])
        drill = self._drill_factory(job)
        publisher = self._publisher_factory(job)
        try:
            report = run_postgres_offsite_backup_pipeline(
                drill,
                publisher,
                backup_id=backup_id,
                cancellation_event=cancellation_event,
            )
        except PostgresOffsiteBackupPipelineError as exc:
            raise PostgresBackupJobExecutorError(str(exc)) from exc
        except Exception as exc:
            raise PostgresBackupJobExecutorError(
                f"off-site backup pipeline failed ({type(exc).__name__})"
            ) from exc
        if cancellation_event.is_set():
            raise PostgresBackupJobExecutorError("backup lease was lost before durability signing")

        manifest_path = Path(self._manifest_path_factory(backup_id))
        if manifest_path.is_symlink() or manifest_path.exists():
            raise PostgresBackupJobExecutorError("signed manifest destination must be a new regular-file path")
        if not manifest_path.parent.is_dir() or manifest_path.parent.is_symlink():
            raise PostgresBackupJobExecutorError("signed manifest directory must be pre-provisioned and non-symlinked")

        try:
            signed = sign_postgres_durability_manifest_with_kms(
                source_dsn=self._source_dsn,
                restore_and_offsite_report=report,
                kms_key_id=self._expected_signing_key_arn,
                expected_signing_key_arn=self._expected_signing_key_arn,
                manifest_path=manifest_path,
                s3_client=self._s3_client,
                expected_restore_attestor_key_arn=self._expected_restore_attestor_key_arn,
                restore_attestor_kms_client=self._restore_attestor_kms_client,
                kms_client=self._kms_client,
            )
        except Exception as exc:
            raise PostgresBackupJobExecutorError(
                f"durability manifest signing failed ({type(exc).__name__})"
            ) from exc

        if (
            signed.get("status") != "DURABILITY_MANIFEST_SIGNED"
            or signed.get("production_durable_claim_trusted") is not True
            or not manifest_path.is_file()
            or manifest_path.is_symlink()
        ):
            raise PostgresBackupJobExecutorError("KMS signer did not produce trusted manifest evidence")
        if cancellation_event.is_set():
            manifest_path.unlink(missing_ok=True)
            raise PostgresBackupJobExecutorError("backup lease was lost during durability signing")

        try:
            descriptor = os.open(
                manifest_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                manifest_stat = os.fstat(descriptor)
                if not stat.S_ISREG(manifest_stat.st_mode) or manifest_stat.st_size <= 0 or manifest_stat.st_size > 64 * 1024:
                    raise PostgresBackupJobExecutorError("signed manifest size or file type is invalid")
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    manifest_bytes = stream.read(64 * 1024 + 1)
                if len(manifest_bytes) > 64 * 1024:
                    raise PostgresBackupJobExecutorError("signed manifest exceeds the size limit")
            finally:
                os.close(descriptor)

            file_digest = hashlib.sha256(manifest_bytes).hexdigest()
            offsite = report["offsite_publication"]
            bucket = offsite["bucket"]
            kms_key_ref = offsite["kms_key_ref"]
            retention_until = datetime.fromisoformat(
                offsite["retention_until"].replace("Z", "+00:00")
            )
            if retention_until.tzinfo is None or retention_until.utcoffset() is None:
                raise PostgresBackupJobExecutorError("off-site retention timestamp must include a timezone")
            object_key = f"attestations/{backup_id}/{file_digest}.json"
            attestation_ref = f"s3://{bucket}/{object_key}"
            if len(attestation_ref) > 200:
                raise PostgresBackupJobExecutorError("content-addressed attestation reference exceeds database limit")

            put_result = self._s3_client.put_object(
                Bucket=bucket,
                Key=object_key,
                Body=manifest_bytes,
                ContentType="application/json",
                ServerSideEncryption="aws:kms",
                SSEKMSKeyId=kms_key_ref,
                ObjectLockMode="COMPLIANCE",
                ObjectLockRetainUntilDate=retention_until,
                IfNoneMatch="*",
                Metadata={"manifest-sha256": file_digest},
            )
            version_id = put_result.get("VersionId")
            if not isinstance(version_id, str) or not version_id or version_id == "null":
                raise PostgresBackupJobExecutorError("S3 did not return an immutable manifest version")

            head = self._s3_client.head_object(
                Bucket=bucket,
                Key=object_key,
                VersionId=version_id,
            )
            actual_retention = head.get("ObjectLockRetainUntilDate")
            if (
                head.get("VersionId") != version_id
                or head.get("ContentLength") != len(manifest_bytes)
                or head.get("ServerSideEncryption") != "aws:kms"
                or head.get("SSEKMSKeyId") != kms_key_ref
                or head.get("ObjectLockMode") != "COMPLIANCE"
                or not isinstance(actual_retention, datetime)
                or actual_retention < retention_until
                or head.get("Metadata", {}).get("manifest-sha256") != file_digest
            ):
                raise PostgresBackupJobExecutorError("S3 manifest object metadata or retention verification failed")

            downloaded = self._s3_client.get_object(
                Bucket=bucket,
                Key=object_key,
                VersionId=version_id,
            )
            body = downloaded["Body"]
            try:
                readback = body.read(64 * 1024 + 1)
            finally:
                body.close()
            if readback != manifest_bytes:
                raise PostgresBackupJobExecutorError("S3 manifest exact-version read-back checksum mismatch")
            if cancellation_event.is_set():
                manifest_path.unlink(missing_ok=True)
                raise PostgresBackupJobExecutorError("backup lease was lost after immutable manifest publication")
            return SignedBackupManifestArtifact(
                manifest_path=manifest_path,
                attestation_ref=attestation_ref,
                manifest_file_sha256=file_digest,
                s3_version_id=version_id,
            )
        except PostgresBackupJobExecutorError:
            manifest_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            manifest_path.unlink(missing_ok=True)
            raise PostgresBackupJobExecutorError(
                f"immutable manifest publication or verification failed ({type(exc).__name__})"
            ) from exc
