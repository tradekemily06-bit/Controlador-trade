from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from integration.postgres_backup_restore_drill import PostgresBackupRestoreDrill
from integration.postgres_s3_backup_publisher import S3PostgresBackupPublisher


class PostgresOffsiteBackupPipelineError(RuntimeError):
    """Raised when the combined local restore and off-site publication fails."""


def run_postgres_offsite_backup_pipeline(
    drill: PostgresBackupRestoreDrill,
    publisher: S3PostgresBackupPublisher,
    *,
    backup_id: str,
    cancellation_event: Any | None = None,
) -> dict[str, Any]:
    """Run an actual isolated restore drill, then publish that exact archive to S3.

    This operator-only orchestration never signs an attestation or claims
    production durability. The local restore must pass before any upload begins.
    """
    if cancellation_event is not None and cancellation_event.is_set():
        raise PostgresOffsiteBackupPipelineError("backup lease was lost before the restore drill started")
    source_host = urlsplit(drill.source_dsn).hostname
    drill_report = drill.run(backup_id=backup_id)
    if cancellation_event is not None and cancellation_event.is_set():
        raise PostgresOffsiteBackupPipelineError("backup lease was lost during the restore drill")
    if drill_report.get("status") != "RESTORE_DRILL_PASSED":
        raise PostgresOffsiteBackupPipelineError("isolated PostgreSQL restore drill did not pass")
    receipt = drill_report.get("attestation")
    if not isinstance(receipt, dict) or not receipt.get("key_arn") or not receipt.get("signature_b64") or not receipt.get("payload_sha256"):
        raise PostgresOffsiteBackupPipelineError("restore drill has no authenticated receipt from its separate KMS identity")
    if drill_report.get("production_durable_claim_trusted") is not False:
        raise PostgresOffsiteBackupPipelineError("restore drill returned an unexpected durability claim")
    if not drill_report.get("restore_target_isolated") or drill_report.get("restore_target_host") == source_host:
        raise PostgresOffsiteBackupPipelineError("restore drill did not use a separate PostgreSQL host")
    archive_path = drill_report.get("backup_file")
    backup_digest = drill_report.get("backup_sha256")
    if not isinstance(archive_path, str) or not isinstance(backup_digest, str):
        raise PostgresOffsiteBackupPipelineError("restore drill did not return archive evidence")

    if cancellation_event is not None and cancellation_event.is_set():
        raise PostgresOffsiteBackupPipelineError("backup lease was lost before off-site publication")
    offsite_report = publisher.publish(archive_path, backup_id=backup_id)
    if cancellation_event is not None and cancellation_event.is_set():
        raise PostgresOffsiteBackupPipelineError("backup lease was lost during off-site publication")
    if offsite_report.get("status") != "OFFSITE_BACKUP_VERIFIED":
        raise PostgresOffsiteBackupPipelineError("off-site publication was not verified")
    if offsite_report.get("backup_sha256") != backup_digest:
        raise PostgresOffsiteBackupPipelineError("off-site backup checksum differs from restore-tested archive")
    if not all(
        offsite_report.get(flag) is True
        for flag in ("offsite_verified", "kms_encryption_verified", "immutable_retention_verified")
    ):
        raise PostgresOffsiteBackupPipelineError("off-site encryption or retention evidence is incomplete")

    return {
        "status": "RESTORE_AND_OFFSITE_BACKUP_VERIFIED",
        "backup_id": backup_id,
        "backup_sha256": backup_digest,
        "restore_drill": drill_report,
        "offsite_publication": offsite_report,
        "pg_dump_verified": True,
        "pg_restore_verified": True,
        "integrity_verified": True,
        "isolated_restore_verified": True,
        "offsite_verified": True,
        "kms_encryption_verified": True,
        "immutable_retention_verified": True,
        "production_durable_claim_trusted": False,
        "manifest_signed": False,
        "next_required_step": "external controlled signing service must verify and sign the evidence manifest",
    }
