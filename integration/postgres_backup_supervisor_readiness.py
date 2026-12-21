"""Runtime adapter for externally supervised PostgreSQL backup workers.

Only supervision is verified here. Database connectivity, durable persistence,
signed backup artifacts and isolated restore remain separate proofs.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping

from integration.postgres_backup_supervisor_healthcheck import (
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
        if parsed_owner_uid < 0 or not math.isfinite(max_age) or max_age <= 0 or max_restarts < 0:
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


class RenderBackupSupervisorEvidenceError(RuntimeError):
    """Raised when signed Render platform and independent worker evidence is invalid."""


class RenderBackupSupervisorReadinessAdapter:
    """Verify signed evidence assembled independently from Render API and worker lease state.

    The evidence provider must be a separately operated monitor, not the worker
    process. Its signed payload combines Render's service/deploy API state with
    the worker's health heartbeat and an independent PostgreSQL lease monitor.
    This adapter verifies the evidence only; it never calls mutating Render APIs.
    """

    def __init__(
        self,
        *,
        evidence_provider: Any,
        expected_service_id: str,
        signer_key_id: str,
        public_key: bytes,
        max_report_age_seconds: float = 30.0,
        max_restarts: int = 6,
    ) -> None:
        if not callable(evidence_provider):
            raise TypeError("Render supervisor evidence provider must be callable")
        if not isinstance(expected_service_id, str) or not expected_service_id.strip():
            raise ValueError("Render background worker service ID is required")
        if not isinstance(signer_key_id, str) or not signer_key_id.strip() or len(signer_key_id) > 64:
            raise ValueError("Render supervisor signer key ID is invalid")
        if not isinstance(public_key, bytes) or len(public_key) != 32:
            raise ValueError("Render supervisor Ed25519 public key must contain 32 bytes")
        if isinstance(max_report_age_seconds, bool) or not isinstance(max_report_age_seconds, (int, float)):
            raise ValueError("Render supervisor report age limit is invalid")
        if not math.isfinite(float(max_report_age_seconds)) or float(max_report_age_seconds) <= 0:
            raise ValueError("Render supervisor report age limit is invalid")
        if isinstance(max_restarts, bool) or not isinstance(max_restarts, int) or max_restarts < 0:
            raise ValueError("Render supervisor restart limit is invalid")
        self.evidence_provider = evidence_provider
        self.expected_service_id = expected_service_id.strip()
        self.signer_key_id = signer_key_id.strip()
        self.public_key = public_key
        self.max_report_age_seconds = float(max_report_age_seconds)
        self.max_restarts = max_restarts

    @staticmethod
    def _timestamp(value: Any, field: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RenderBackupSupervisorEvidenceError(f"{field} must be a finite timestamp")
        result = float(value)
        if not math.isfinite(result):
            raise RenderBackupSupervisorEvidenceError(f"{field} must be a finite timestamp")
        return result

    def readiness_report(self) -> Mapping[str, Any]:
        import base64
        import json
        import time

        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        try:
            envelope = self.evidence_provider()
        except Exception as exc:
            raise RenderBackupSupervisorEvidenceError("independent Render supervisor evidence is unavailable") from exc
        if not isinstance(envelope, Mapping):
            raise RenderBackupSupervisorEvidenceError("Render supervisor evidence must be an object")
        payload = envelope.get("payload")
        signature_text = envelope.get("signature")
        if not isinstance(payload, Mapping):
            raise RenderBackupSupervisorEvidenceError("signed Render supervisor payload is missing")
        if envelope.get("signer_key_id") != self.signer_key_id:
            raise RenderBackupSupervisorEvidenceError("Render supervisor signer key ID is not trusted")
        if not isinstance(signature_text, str) or not signature_text:
            raise RenderBackupSupervisorEvidenceError("Render supervisor signature is missing")
        try:
            signature = base64.b64decode(signature_text, validate=True)
            if len(signature) != 64:
                raise ValueError("invalid signature length")
            canonical = json.dumps(
                dict(payload), sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            ).encode("utf-8")
            Ed25519PublicKey.from_public_bytes(self.public_key).verify(signature, canonical)
        except (InvalidSignature, ValueError, TypeError, UnicodeError) as exc:
            raise RenderBackupSupervisorEvidenceError("Render supervisor signature is invalid") from exc

        if type(payload.get("schema")) is not int or payload.get("schema") != 1:
            raise RenderBackupSupervisorEvidenceError("unsupported Render supervisor evidence schema")
        if payload.get("manager") != "render":
            raise RenderBackupSupervisorEvidenceError("supervisor evidence is not from Render")
        if payload.get("service_id") != self.expected_service_id:
            raise RenderBackupSupervisorEvidenceError("Render supervisor evidence belongs to another service")
        if payload.get("service_type") != "background_worker":
            raise RenderBackupSupervisorEvidenceError("Render service is not a background worker")
        if payload.get("service_suspended") is not False:
            raise RenderBackupSupervisorEvidenceError("Render background worker is suspended or suspension is unknown")
        if payload.get("deploy_status") != "live":
            raise RenderBackupSupervisorEvidenceError("Render background worker has no live deploy")
        deploy_id = payload.get("deploy_id")
        if not isinstance(deploy_id, str) or not deploy_id.strip() or len(deploy_id) > 256:
            raise RenderBackupSupervisorEvidenceError("Render live deploy identity is invalid")

        restart_count = payload.get("restart_count")
        if isinstance(restart_count, bool) or not isinstance(restart_count, int) or restart_count < 0:
            raise RenderBackupSupervisorEvidenceError("Render worker restart count is invalid")
        if restart_count > self.max_restarts:
            raise RenderBackupSupervisorEvidenceError("Render worker restart count exceeds the configured limit")
        restart_window = payload.get("restart_window_seconds")
        if isinstance(restart_window, bool) or restart_window != 3600:
            raise RenderBackupSupervisorEvidenceError("Render restart count must cover the exact rolling one-hour window")

        now = time.time()
        observed = self._timestamp(payload.get("observed_at_unix"), "observed_at_unix")
        report_age = now - observed
        if report_age < -5.0 or report_age > self.max_report_age_seconds:
            raise RenderBackupSupervisorEvidenceError("Render supervisor report is stale or from the future")

        worker = payload.get("worker_health")
        if not isinstance(worker, Mapping) or worker.get("process_healthy") is not True:
            raise RenderBackupSupervisorEvidenceError("backup worker process heartbeat is not healthy")
        if worker.get("state") not in {"RUNNING", "DEGRADED"}:
            raise RenderBackupSupervisorEvidenceError("backup worker process is not running")
        if worker.get("backup_readiness") is not False:
            raise RenderBackupSupervisorEvidenceError("worker health must not claim backup readiness")
        worker_observed = self._timestamp(worker.get("observed_at_unix"), "worker_health.observed_at_unix")
        worker_age = now - worker_observed
        if worker_age < -5.0 or worker_age > self.max_report_age_seconds:
            raise RenderBackupSupervisorEvidenceError("backup worker heartbeat is stale or from the future")

        lease = payload.get("lease_monitor")
        if not isinstance(lease, Mapping) or lease.get("active") is not True:
            raise RenderBackupSupervisorEvidenceError("independent PostgreSQL lease monitor is not active")
        if lease.get("worker_progress_verified") is not True:
            raise RenderBackupSupervisorEvidenceError("independent monitor has not verified worker progress")
        lease_observed = self._timestamp(lease.get("observed_at_unix"), "lease_monitor.observed_at_unix")
        lease_age = now - lease_observed
        if lease_age < -5.0 or lease_age > self.max_report_age_seconds:
            raise RenderBackupSupervisorEvidenceError("independent lease monitor evidence is stale or from the future")
        lease_heartbeat = self._timestamp(
            lease.get("last_lease_heartbeat_at_unix"),
            "lease_monitor.last_lease_heartbeat_at_unix",
        )
        lease_heartbeat_age = now - lease_heartbeat
        if lease_heartbeat_age < -5.0 or lease_heartbeat_age > self.max_report_age_seconds:
            raise RenderBackupSupervisorEvidenceError("backup worker lease heartbeat is stale or from the future")

        # A fresh signed envelope must not combine a monitor snapshot with
        # heartbeat timestamps that occur after that snapshot. Otherwise an
        # independently operated monitor could accidentally attest to progress
        # it had not observed yet.
        if worker_observed > observed + 5.0 or lease_observed > observed + 5.0:
            raise RenderBackupSupervisorEvidenceError(
                "worker or lease evidence is newer than the signed supervisor snapshot"
            )
        if lease_heartbeat > lease_observed + 5.0:
            raise RenderBackupSupervisorEvidenceError(
                "worker lease heartbeat is newer than the independent lease-monitor snapshot"
            )

        return {
            "worker_supervised": True,
            "supervision_verified": True,
            "supervisor": "render",
            "service_id": self.expected_service_id,
            "service_type": "background_worker",
            "deploy_id": deploy_id,
            "restart_count": restart_count,
            "restart_window_seconds": restart_window,
            "report_age_seconds": report_age,
            "worker_heartbeat_age_seconds": worker_age,
            "lease_monitor_active": True,
            "worker_progress_verified": True,
            "database_connection": "NOT_VERIFIED",
            "persistence_ready": False,
            "backup_restore_proven": False,
            "backup_readiness": False,
            "production_claim_trusted": False,
        }


def _load_evidence_provider(spec: str):
    import importlib

    if not isinstance(spec, str) or ":" not in spec:
        raise ValueError("Render supervisor evidence factory must use module.path:callable syntax")
    module_name, attribute = spec.split(":", 1)
    if (
        not module_name or not attribute
        or any(not part.isidentifier() for part in module_name.split("."))
        or not attribute.isidentifier()
    ):
        raise ValueError("Render supervisor evidence factory reference is malformed")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise ValueError("Render supervisor evidence factory callable is unavailable")
    provider = factory()
    if not callable(provider):
        raise ValueError("Render supervisor evidence factory must return a callable provider")
    return provider


def build_backup_supervisor_readiness_adapter_from_environment() -> (
    PostgresBackupSupervisorReadinessAdapter | RenderBackupSupervisorReadinessAdapter | None
):
    import base64

    render_keys = (
        "CONTROLADOR_RENDER_BACKUP_WORKER_SERVICE_ID",
        "CONTROLADOR_RENDER_BACKUP_SUPERVISOR_KEY_ID",
        "CONTROLADOR_RENDER_BACKUP_SUPERVISOR_PUBLIC_KEY_B64",
        "CONTROLADOR_RENDER_BACKUP_SUPERVISOR_EVIDENCE_FACTORY",
    )
    render_values = [os.getenv(key, "").strip() for key in render_keys]
    systemd_configured = any(
        os.getenv(key, "").strip()
        for key in (
            "CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE",
            "CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID",
            "CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT",
        )
    )
    if any(render_values):
        if systemd_configured:
            raise ValueError("configure exactly one backup supervisor mode: Render or systemd")
        if not all(render_values):
            raise ValueError("Render backup supervisor configuration is incomplete")
        try:
            public_key = base64.b64decode(render_values[2], validate=True)
            max_age = float(os.getenv("CONTROLADOR_RENDER_BACKUP_SUPERVISOR_MAX_AGE_SECONDS", "30"))
            max_restarts = int(os.getenv("CONTROLADOR_RENDER_BACKUP_SUPERVISOR_MAX_RESTARTS", "6"), 10)
        except (ValueError, TypeError) as exc:
            raise ValueError("Render backup supervisor numeric or public-key configuration is invalid") from exc
        if len(public_key) != 32 or not math.isfinite(max_age) or max_age <= 0 or max_restarts < 0:
            raise ValueError("Render backup supervisor limits or Ed25519 public key are invalid")
        return RenderBackupSupervisorReadinessAdapter(
            evidence_provider=_load_evidence_provider(render_values[3]),
            expected_service_id=render_values[0],
            signer_key_id=render_values[1],
            public_key=public_key,
            max_report_age_seconds=max_age,
            max_restarts=max_restarts,
        )
    return PostgresBackupSupervisorReadinessAdapter.from_environment()
