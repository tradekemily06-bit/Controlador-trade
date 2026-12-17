from __future__ import annotations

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
            raise PostgresBackupJobExecutorError("backup lease was lost during durability signing")
        return manifest_path
