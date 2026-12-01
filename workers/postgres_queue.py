from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from saas.contracts import TenantContext


@dataclass(frozen=True)
class JobLease:
    job_id: str
    tenant_id: str
    idempotency_key: str
    job_type: str
    payload: dict[str, Any]
    attempts: int
    worker_id: str
    fencing_token: int
    lease_expires_at: datetime


class LeaseLostError(RuntimeError):
    """Raised when a worker tries to act with an expired or superseded lease."""


class PostgresTenantJobQueue:
    """PostgreSQL-backed tenant queue with at-least-once delivery semantics.

    A lease is not an exactly-once guarantee. Handlers must be idempotent and
    external side effects must use their own idempotency/reconciliation key.
    """

    def __init__(self, dsn: str | None = None, *, connect_factory=None) -> None:
        self.dsn = (dsn if dsn is not None else os.environ.get("CONTROLADOR_POSTGRES_DSN", "")).strip()
        if not self.dsn and connect_factory is None:
            raise ValueError("CONTROLADOR_POSTGRES_DSN is required")
        self._connect_factory = connect_factory

    def _connect(self):
        if self._connect_factory is not None:
            return self._connect_factory(self.dsn)
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - deployment extra
            raise RuntimeError("Install requirements-storage.txt to use PostgreSQL workers") from exc
        return psycopg.connect(self.dsn)

    @staticmethod
    def _tenant(context: TenantContext) -> str:
        if not isinstance(context, TenantContext):
            raise PermissionError("trusted SaaS TenantContext is required")
        try:
            context.validate()
        except ValueError as exc:
            raise PermissionError("valid trusted SaaS TenantContext is required") from exc
        return context.tenant_id

    @staticmethod
    def _text(value: str, field: str, maximum: int = 255) -> str:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
            raise ValueError(f"{field} is required and must be at most {maximum} characters")
        return value.strip()

    @staticmethod
    def _json(value: dict[str, Any], field: str) -> str:
        if not isinstance(value, dict):
            raise ValueError(f"{field} must be an object")
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must contain valid JSON values") from exc

    @staticmethod
    def _set_tenant(connection: Any, tenant_id: str):
        cursor = connection.cursor()
        cursor.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
        return cursor

    def enqueue(
        self,
        context: TenantContext,
        *,
        idempotency_key: str,
        job_type: str,
        payload: dict[str, Any],
        max_attempts: int = 5,
    ) -> str:
        tenant = self._tenant(context)
        key = self._text(idempotency_key, "idempotency_key")
        kind = self._text(job_type, "job_type", 128)
        encoded = self._json(payload, "payload")
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not 1 <= max_attempts <= 100:
            raise ValueError("max_attempts must be between 1 and 100")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    INSERT INTO public.worker_jobs
                        (tenant_id, idempotency_key, job_type, payload, max_attempts)
                    VALUES (%s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                    RETURNING job_id::text, payload::text, job_type
                    """,
                    (tenant, key, kind, encoded, max_attempts),
                )
                row = cursor.fetchone()
                if row is None:
                    cursor.execute(
                        """
                        SELECT job_id::text, payload::text, job_type
                        FROM public.worker_jobs
                        WHERE tenant_id = %s AND idempotency_key = %s
                        """,
                        (tenant, key),
                    )
                    row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("idempotent enqueue could not resolve the existing job")
                if json.loads(row[1]) != json.loads(encoded) or row[2] != kind:
                    raise ValueError("idempotency_key already exists with a different job payload")
                return str(row[0])

    def claim(
        self,
        context: TenantContext,
        *,
        worker_id: str,
        lease_seconds: int = 30,
    ) -> JobLease | None:
        tenant = self._tenant(context)
        worker = self._text(worker_id, "worker_id")
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 5 and 3600")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                # A worker may crash on its final allowed attempt. Expire that
                # lease into DEAD before looking for claimable work.
                cursor.execute(
                    """
                    UPDATE public.worker_jobs
                    SET status = 'DEAD', lease_owner = NULL,
                        lease_expires_at = NULL, updated_at = now()
                    WHERE tenant_id = %s AND status = 'RUNNING'
                      AND lease_expires_at <= now() AND attempts >= max_attempts
                    """,
                    (tenant,),
                )
                cursor.execute(
                    """
                    WITH candidate AS (
                        SELECT job_id
                        FROM public.worker_jobs
                        WHERE tenant_id = %s
                          AND attempts < max_attempts
                          AND (
                              (status IN ('QUEUED', 'RETRY') AND available_at <= now())
                              OR (status = 'RUNNING' AND lease_expires_at <= now())
                          )
                        ORDER BY priority DESC, available_at ASC, created_at ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE public.worker_jobs AS job
                    SET status = 'RUNNING',
                        lease_owner = %s,
                        lease_expires_at = now() + (%s * interval '1 second'),
                        heartbeat_at = now(),
                        fencing_token = fencing_token + 1,
                        attempts = attempts + 1,
                        updated_at = now()
                    FROM candidate
                    WHERE job.job_id = candidate.job_id
                    RETURNING job.job_id::text, job.tenant_id, job.idempotency_key,
                              job.job_type, job.payload::text, job.attempts,
                              job.lease_owner, job.fencing_token, job.lease_expires_at
                    """,
                    (tenant, worker, lease_seconds),
                )
                row = cursor.fetchone()
        if row is None:
            return None
        return JobLease(
            job_id=str(row[0]), tenant_id=str(row[1]), idempotency_key=str(row[2]),
            job_type=str(row[3]), payload=json.loads(row[4]), attempts=int(row[5]),
            worker_id=str(row[6]), fencing_token=int(row[7]), lease_expires_at=row[8],
        )

    def heartbeat(self, context: TenantContext, lease: JobLease, *, lease_seconds: int = 30) -> bool:
        tenant = self._tenant(context)
        if lease.tenant_id != tenant:
            raise PermissionError("lease tenant does not match trusted context")
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 5 and 3600")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    UPDATE public.worker_jobs
                    SET heartbeat_at = now(),
                        lease_expires_at = now() + (%s * interval '1 second'),
                        updated_at = now()
                    WHERE tenant_id = %s AND job_id = %s::uuid
                      AND status = 'RUNNING' AND lease_owner = %s
                      AND fencing_token = %s AND lease_expires_at > now()
                    """,
                    (lease_seconds, tenant, lease.job_id, lease.worker_id, lease.fencing_token),
                )
                return cursor.rowcount == 1

    def complete(self, context: TenantContext, lease: JobLease, *, result: dict[str, Any]) -> None:
        tenant = self._tenant(context)
        if lease.tenant_id != tenant:
            raise PermissionError("lease tenant does not match trusted context")
        encoded = self._json(result, "result")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    UPDATE public.worker_jobs
                    SET status = 'SUCCEEDED', result = %s::jsonb,
                        lease_owner = NULL, lease_expires_at = NULL,
                        heartbeat_at = now(), updated_at = now()
                    WHERE tenant_id = %s AND job_id = %s::uuid
                      AND status = 'RUNNING' AND lease_owner = %s
                      AND fencing_token = %s AND lease_expires_at > now()
                    """,
                    (encoded, tenant, lease.job_id, lease.worker_id, lease.fencing_token),
                )
                if cursor.rowcount != 1:
                    raise LeaseLostError("job lease expired or was superseded; completion rejected")

    def fail(
        self,
        context: TenantContext,
        lease: JobLease,
        *,
        error_code: str,
        retry_delay_seconds: int = 30,
    ) -> None:
        tenant = self._tenant(context)
        if lease.tenant_id != tenant:
            raise PermissionError("lease tenant does not match trusted context")
        code = self._text(error_code, "error_code", 128)
        if not isinstance(retry_delay_seconds, int) or isinstance(retry_delay_seconds, bool) or not 0 <= retry_delay_seconds <= 86400:
            raise ValueError("retry_delay_seconds must be between 0 and 86400")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    UPDATE public.worker_jobs
                    SET status = CASE WHEN attempts >= max_attempts THEN 'DEAD' ELSE 'RETRY' END,
                        last_error_code = %s,
                        available_at = now() + (%s * interval '1 second'),
                        lease_owner = NULL, lease_expires_at = NULL,
                        heartbeat_at = now(), updated_at = now()
                    WHERE tenant_id = %s AND job_id = %s::uuid
                      AND status = 'RUNNING' AND lease_owner = %s
                      AND fencing_token = %s AND lease_expires_at > now()
                    """,
                    (code, retry_delay_seconds, tenant, lease.job_id, lease.worker_id, lease.fencing_token),
                )
                if cursor.rowcount != 1:
                    raise LeaseLostError("job lease expired or was superseded; failure update rejected")
