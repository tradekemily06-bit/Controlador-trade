"""Runtime adapter for externally supervised PostgreSQL backup workers.

Only supervision is verified here. Database connectivity, durable persistence,
signed backup artifacts and isolated restore remain separate proofs.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Mapping

from integration.postgres_backup_supervisor_healthcheck import (
    BackupSupervisorEvidenceError,
    verify_backup_supervisor_evidence,
)


class PostgresBackupSupervisorReadinessAdapter:
    """Read-only bridge from deployment-owned supervisor report to runtime status."""

    def __init__(
        self,
        *,
        report_file: str | Path,
        expected_owner_uid: int,
        expected_unit: str,
        max_report_age_seconds: float = 30.0,
        max_restarts: int = 6,
    ) -> None:
        self.report_file = Path(report_file)
        self.expected_owner_uid = expected_owner_uid
        self.expected_unit = expected_unit
        self.max_report_age_seconds = max_report_age_seconds
        self.max_restarts = max_restarts

    @classmethod
    def from_environment(cls) -> "PostgresBackupSupervisorReadinessAdapter | None":
        report_file = os.getenv("CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE", "").strip()
        owner_uid = os.getenv("CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID", "").strip()
        unit = os.getenv("CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT", "").strip()
        if not report_file and not owner_uid and not unit:
            return None
        if not report_file or not owner_uid or not unit:
            raise ValueError("external backup supervisor configuration is incomplete")
        try:
            parsed_owner_uid = int(owner_uid, 10)
            max_age = float(os.getenv("CONTROLADOR_BACKUP_SUPERVISOR_MAX_AGE_SECONDS", "30"))
            max_restarts = int(os.getenv("CONTROLADOR_BACKUP_SUPERVISOR_MAX_RESTARTS", "6"), 10)
        except ValueError as exc:
            raise ValueError("external backup supervisor numeric configuration is invalid") from exc
        if parsed_owner_uid < 0 or max_age <= 0 or max_restarts < 0:
            raise ValueError("external backup supervisor limits are invalid")
        return cls(
            report_file=report_file,
            expected_owner_uid=parsed_owner_uid,
            expected_unit=unit,
            max_report_age_seconds=max_age,
            max_restarts=max_restarts,
        )

    def readiness_report(self) -> Mapping[str, Any]:
        return verify_backup_supervisor_evidence(
            self.report_file,
            expected_owner_uid=self.expected_owner_uid,
            expected_unit=self.expected_unit,
            max_report_age_seconds=self.max_report_age_seconds,
            max_restarts=self.max_restarts,
        )


def build_backup_supervisor_readiness_adapter_from_environment() -> (
    PostgresBackupSupervisorReadinessAdapter | None
):
    return PostgresBackupSupervisorReadinessAdapter.from_environment()
