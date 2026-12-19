from __future__ import annotations

import math
import re
import threading
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import UUID

from security.postgres_backup_attestation_completion import (
    PostgresBackupCompletionError,
    PostgresBackupLeaseNoLongerCurrent,
)


class PostgresBackupWorkerError(RuntimeError):
    """Raised when the PostgreSQL backup worker cannot safely proceed."""


class PostgresBackupWorker:
    """One-claim-at-a-time worker using only the dedicated PostgreSQL function API.

    The injected execute_backup callback must run the isolated restore + off-site
    pipeline and external KMS signing, returning the signed manifest path. The
    separate completion service verifies that manifest and uses the verifier
    database identity. This worker never reads or writes backup-control tables.
    """

    _HEARTBEAT_STOP_TIMEOUT_SECONDS = 10.0

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        execute_backup: Callable[[dict[str, Any], threading.Event], str | Path],
        completion_service: Any,
        *,
        idle_interval_seconds: float = 5.0,
        heartbeat_max_interval_seconds: float = 30.0,
        failure_code_classifier: Callable[[BaseException], str] | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise ValueError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "backup_control_worker_allowed", False) is not True:
            raise ValueError("dedicated backup worker authority is required")
        if not callable(execute_backup):
            raise TypeError("execute_backup must be callable")
        if not callable(getattr(completion_service, "verify_and_complete", None)):
            raise TypeError("completion_service must expose verify_and_complete")
        for name, value in (
            ("idle_interval_seconds", idle_interval_seconds),
            ("heartbeat_max_interval_seconds", heartbeat_max_interval_seconds),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise ValueError(f"{name} must be a finite positive number")
        self._connection_factory = connection_factory
        self._execute_backup = execute_backup
        self._completion_service = completion_service
        self._idle_interval = float(idle_interval_seconds)
        self._heartbeat_max_interval = float(heartbeat_max_interval_seconds)
        self._failure_code_classifier = failure_code_classifier or self._default_failure_code

    @staticmethod
    def _default_failure_code(exc: BaseException) -> str:
        if isinstance(exc, PostgresBackupCompletionError):
            return "BACKUP_ATTESTATION_FAILED"
        if exc.__class__.__name__.startswith("PostgresDurabilitySigning"):
            return "BACKUP_SIGNING_FAILED"
        return "BACKUP_PIPELINE_FAILED"

    def _open_worker_session(self) -> tuple[Any, Any]:
        connection = self._connection_factory()
        try:
            cursor = connection.cursor()
            cursor.execute("SET ROLE controlador_backup_worker")
            return connection, cursor
        except Exception:
            connection.close()
            raise

    def _materialize_and_claim(self) -> tuple[dict[str, Any] | None, float, int]:
        connection = None
        cursor = None
        try:
            connection, cursor = self._open_worker_session()
            cursor.execute("SELECT backup_control.materialize_due_occurrences()")
            materialized_row = cursor.fetchone()
            materialized_value = materialized_row[0] if materialized_row else 0
            if (
                isinstance(materialized_value, bool)
                or not isinstance(materialized_value, int)
                or materialized_value < 0
            ):
                raise PostgresBackupWorkerError(
                    "backup occurrence materialization returned an invalid count"
                )
            materialized = materialized_value

            cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
            claim = cursor.fetchone()
            if claim is None:
                connection.commit()
                return None, 0.0, materialized

            if not isinstance(claim, (tuple, list)) or len(claim) != 7:
                raise PostgresBackupWorkerError("backup claim returned an unexpected result shape")
            run_id, schedule_id, scheduled_for, attempt_count, fencing_token, lease_token, lease_expires_at = claim
            try:
                normalized_run_id = str(UUID(str(run_id)))
                normalized_schedule_id = str(UUID(str(schedule_id)))
            except (TypeError, ValueError, AttributeError) as exc:
                raise PostgresBackupWorkerError("backup claim returned an invalid run or schedule identifier") from exc
            if (
                isinstance(attempt_count, bool)
                or not isinstance(attempt_count, int)
                or attempt_count < 1
                or isinstance(fencing_token, bool)
                or not isinstance(fencing_token, int)
                or fencing_token < 1
            ):
                raise PostgresBackupWorkerError(
                    "backup claim returned an invalid attempt count or fencing token"
                )
            if (
                not isinstance(scheduled_for, datetime)
                or scheduled_for.tzinfo is None
                or scheduled_for.utcoffset() is None
            ):
                raise PostgresBackupWorkerError("backup claim returned an invalid scheduled timestamp")
            if not isinstance(lease_token, (bytes, bytearray)) or len(lease_token) != 32:
                raise PostgresBackupWorkerError("backup claim returned an invalid lease token")
            cursor.execute(
                "SELECT GREATEST(0, EXTRACT(EPOCH FROM (%s::timestamptz - clock_timestamp())))",
                (lease_expires_at,),
            )
            lease_row = cursor.fetchone()
            lease_value = lease_row[0] if lease_row and lease_row[0] is not None else 0.0
            if (
                isinstance(lease_value, bool)
                or not isinstance(lease_value, (int, float, Decimal))
                or not math.isfinite(float(lease_value))
                or float(lease_value) <= 0
            ):
                raise PostgresBackupWorkerError("backup lease has no valid remaining database-time validity")
            lease_seconds = float(lease_value)
            connection.commit()
            job = {
                "run_id": normalized_run_id,
                "schedule_id": normalized_schedule_id,
                "scheduled_for": scheduled_for,
                "attempt_count": int(attempt_count),
                "fencing_token": int(fencing_token),
                "lease_token": bytes(lease_token),
                "lease_expires_at": lease_expires_at,
            }
            return job, lease_seconds, materialized
        except Exception:
            if connection is not None:
                connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            if connection is not None:
                connection.close()

    def _renew_once(self, job: dict[str, Any]) -> bool:
        connection = None
        cursor = None
        try:
            connection, cursor = self._open_worker_session()
            cursor.execute(
                """
                SELECT backup_control.renew_backup_run_lease(%s, %s, %s)
                """,
                (job["run_id"], job["lease_token"], job["fencing_token"]),
            )
            row = cursor.fetchone()
            renewed = bool(row and row[0] is True)
            connection.commit()
            return renewed
        except Exception:
            if connection is not None:
                connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            if connection is not None:
                connection.close()

    def _start_heartbeat(
        self,
        job: dict[str, Any],
        lease_seconds: float,
    ) -> tuple[threading.Event, threading.Event, threading.Thread]:
        stop_event = threading.Event()
        lease_lost = threading.Event()
        interval = min(self._heartbeat_max_interval, max(0.1, lease_seconds / 3.0))

        def heartbeat() -> None:
            while not stop_event.wait(interval):
                try:
                    if not self._renew_once(job):
                        lease_lost.set()
                        return
                except Exception:
                    lease_lost.set()
                    return

        thread = threading.Thread(
            target=heartbeat,
            name=f"postgres-backup-lease-{job['run_id']}",
            daemon=True,
        )
        thread.start()
        return stop_event, lease_lost, thread

    @staticmethod
    def _stop_heartbeat(
        stop_event: threading.Event,
        thread: threading.Thread,
    ) -> bool:
        stop_event.set()
        thread.join(timeout=PostgresBackupWorker._HEARTBEAT_STOP_TIMEOUT_SECONDS)
        return not thread.is_alive()

    def _record_failure(self, job: dict[str, Any], error_code: str) -> str:
        if not isinstance(error_code, str) or re.fullmatch(r"[A-Z0-9_]{1,80}", error_code) is None:
            raise PostgresBackupWorkerError("failure classifier returned an invalid database error code")
        connection = None
        cursor = None
        try:
            connection, cursor = self._open_worker_session()
            cursor.execute(
                """
                SELECT backup_control.fail_backup_run(%s, %s, %s, %s)
                """,
                (job["run_id"], job["lease_token"], job["fencing_token"], error_code),
            )
            row = cursor.fetchone()
            status = str(row[0]) if row and row[0] else "UNKNOWN"
            connection.commit()
            return status
        except Exception:
            if connection is not None:
                connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            if connection is not None:
                connection.close()

    def run_once(self) -> dict[str, Any]:
        job, lease_seconds, materialized = self._materialize_and_claim()
        if job is None:
            return {"status": "IDLE", "materialized_occurrences": materialized}

        stop_event, lease_lost, heartbeat_thread = self._start_heartbeat(job, lease_seconds)
        manifest_result = None
        try:
            pipeline_context = {
                key: value
                for key, value in job.items()
                if key not in {"lease_token", "lease_expires_at"}
            }
            manifest_result = self._execute_backup(pipeline_context, lease_lost)
            heartbeat_stopped = self._stop_heartbeat(stop_event, heartbeat_thread)
            if not heartbeat_stopped:
                lease_lost.set()
            if lease_lost.is_set():
                return {
                    "status": "LEASE_LOST",
                    "run_id": job["run_id"],
                    "materialized_occurrences": materialized,
                }
            manifest_path = getattr(manifest_result, "manifest_path", manifest_result)
            attestation_ref = getattr(manifest_result, "attestation_ref", None)
            attestation_object_version = getattr(manifest_result, "s3_version_id", None)
            if not isinstance(manifest_path, (str, Path)):
                raise PostgresBackupWorkerError("backup pipeline did not return a signed manifest path")
            if attestation_ref is not None and (
                not isinstance(attestation_object_version, str)
                or not attestation_object_version
                or attestation_object_version == "null"
            ):
                raise PostgresBackupWorkerError("backup pipeline did not return the exact immutable manifest version")

            completion = self._completion_service.verify_and_complete(
                run_id=job["run_id"],
                lease_token=job["lease_token"],
                fencing_token=job["fencing_token"],
                manifest_path=manifest_path,
                attestation_ref=attestation_ref,
                attestation_object_version=attestation_object_version,
            )
            if (
                not isinstance(completion, Mapping)
                or completion.get("status") != "COMPLETED"
                or completion.get("run_id") != job["run_id"]
            ):
                raise PostgresBackupWorkerError(
                    "backup completion service did not confirm this exact run as completed"
                )
            return {
                "status": "COMPLETED",
                "run_id": job["run_id"],
                "attempt_count": job["attempt_count"],
                "attestation_ref": completion.get("attestation_ref", attestation_ref),
                "manifest_s3_version_id": getattr(manifest_result, "s3_version_id", None),
                "materialized_occurrences": materialized,
            }
        except Exception as exc:
            heartbeat_stopped = self._stop_heartbeat(stop_event, heartbeat_thread)
            if not heartbeat_stopped:
                lease_lost.set()
            if lease_lost.is_set() or isinstance(exc, PostgresBackupLeaseNoLongerCurrent):
                return {
                    "status": "LEASE_LOST",
                    "run_id": job["run_id"],
                    "materialized_occurrences": materialized,
                }
            error_code = self._failure_code_classifier(exc)
            status = self._record_failure(job, error_code)
            if status not in {"RETRY", "FAILED"}:
                return {
                    "status": "LEASE_LOST",
                    "run_id": job["run_id"],
                    "materialized_occurrences": materialized,
                }
            return {
                "status": status,
                "run_id": job["run_id"],
                "error_code": error_code,
                "materialized_occurrences": materialized,
            }
        finally:
            self._stop_heartbeat(stop_event, heartbeat_thread)
            cleanup = getattr(manifest_result, "cleanup", None)
            if callable(cleanup):
                cleanup()

    def run_forever(self, stop_event: threading.Event) -> None:
        if not isinstance(stop_event, threading.Event):
            raise TypeError("stop_event must be a threading.Event")
        while not stop_event.is_set():
            result = self.run_once()
            if result.get("status") == "IDLE":
                stop_event.wait(self._idle_interval)
