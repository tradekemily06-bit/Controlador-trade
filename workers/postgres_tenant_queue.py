from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping

from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext, require_tenant_context


class JobLeaseError(RuntimeError):
    pass


@dataclass(frozen=True)
class TenantJobLease:
    job_id: str
    tenant_id: str
    subject_id: str
    job_type: str
    payload: dict[str, Any]
    worker_id: str
    attempts: int
    fencing_token: int
    lease_expires_at: datetime


class PostgresTenantJobQueue:
    """PostgreSQL job queue requiring a signed, request-scoped DB connection factory."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "request_scoped", False) is not True:
            raise RuntimeError("worker queue requires PostgresTenantAssertionConnectionFactory")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self.connection_factory = connection_factory
        self.schema_connection_factory = schema_connection_factory
        self.production_durable = getattr(connection_factory, "production_durable", False) is True
        self._ready = False

    @property
    def ready_for_production(self) -> bool:
        return self._ready and self.production_durable

    def initialize_schema(self) -> None:
        if self.schema_connection_factory is None:
            raise RuntimeError("a separate trusted schema migration factory is required")
        if getattr(self.schema_connection_factory, "shared_database", False) is not True:
            raise RuntimeError("schema factory must attest to the shared PostgreSQL database")
        if getattr(self.schema_connection_factory, "production_durable", False) is not True:
            raise RuntimeError("schema factory must attest to production durability")
        PostgresTenantStorage(
            self.connection_factory,
            schema_connection_factory=self.schema_connection_factory,
        ).initialize_schema()
        self._ready = True

    def _connect(self):
        if not self._ready:
            raise RuntimeError("PostgreSQL tenant worker queue schema has not been initialized")
        return self.connection_factory()

    @staticmethod
    def _context(context: TenantContext) -> tuple[str, str]:
        verified = require_tenant_context(context)
        return verified.tenant_id, verified.subject_id

    @staticmethod
    def _json_object(value: Any, field: str) -> str:
        if not isinstance(value, Mapping):
            raise ValueError(f"{field} must be an object")
        try:
            return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be JSON serializable") from exc

    @staticmethod
    def _worker_id(value: Any) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > 128:
            raise ValueError("worker_id is invalid")
        return value.strip()

    @staticmethod
    def _lease(row: tuple[Any, ...]) -> TenantJobLease:
        return TenantJobLease(
            job_id=str(row[0]),
            tenant_id=str(row[1]),
            subject_id=str(row[2]),
            job_type=str(row[3]),
            payload=json.loads(row[4]) if isinstance(row[4], str) else dict(row[4]),
            worker_id=str(row[5]),
            attempts=int(row[6]),
            fencing_token=int(row[7]),
            lease_expires_at=row[8],
        )

    def enqueue(
        self,
        context: TenantContext,
        *,
        idempotency_key: str,
        job_type: str,
        payload: Mapping[str, Any],
        max_attempts: int = 5,
        priority: int = 0,
    ) -> str:
        tenant_id, subject_id = self._context(context)
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 255:
            raise ValueError("idempotency_key is invalid")
        if not isinstance(job_type, str) or not job_type.strip() or len(job_type) > 128:
            raise ValueError("job_type is invalid")
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 100:
            raise ValueError("max_attempts must be between 1 and 100")
        if isinstance(priority, bool) or not isinstance(priority, int) or not -1000 <= priority <= 1000:
            raise ValueError("priority is invalid")
        payload_json = self._json_object(payload, "payload")
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO worker_jobs
                    (tenant_id,subject_id,idempotency_key,job_type,payload,max_attempts,priority)
                VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s)
                ON CONFLICT (tenant_id,subject_id,idempotency_key) DO NOTHING
                RETURNING job_id::text,payload::text,job_type
                """,
                (tenant_id,subject_id,idempotency_key.strip(),job_type.strip(),payload_json,max_attempts,priority),
            )
            row = cursor.fetchone()
            if row is not None:
                connection.commit()
                return str(row[0])
            cursor.execute(
                """
                SELECT job_id::text,payload::text,job_type,max_attempts,priority
                FROM worker_jobs
                WHERE tenant_id=%s AND subject_id=%s AND idempotency_key=%s
                """,
                (tenant_id,subject_id,idempotency_key.strip()),
            )
            existing = cursor.fetchone()
            if existing is None:
                raise JobLeaseError("idempotent job record is not visible in the authenticated scope")
            existing_payload = json.loads(existing[1]) if isinstance(existing[1], str) else dict(existing[1])
            if (
                existing[2] != job_type.strip()
                or existing_payload != dict(payload)
                or int(existing[3]) != max_attempts
                or int(existing[4]) != priority
            ):
                raise JobLeaseError("idempotency key was reused with a different job contract")
            connection.commit()
            return str(existing[0])
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def claim(
        self,
        context: TenantContext,
        *,
        worker_id: str,
        lease_seconds: int = 30,
    ) -> TenantJobLease | None:
        tenant_id, subject_id = self._context(context)
        worker = self._worker_id(worker_id)
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 5 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be between 5 and 300")
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE worker_jobs
                SET status=CASE WHEN attempts>=max_attempts THEN 'DEAD' ELSE 'RETRY' END,
                    lease_owner=NULL,lease_expires_at=NULL,available_at=now(),
                    last_error_code='LEASE_EXPIRED',updated_at=now()
                WHERE tenant_id=%s AND subject_id=%s
                  AND status='RUNNING' AND lease_expires_at<=now()
                """,
                (tenant_id,subject_id),
            )
            cursor.execute(
                """
                WITH candidate AS (
                    SELECT job_id
                    FROM worker_jobs
                    WHERE tenant_id=%s AND subject_id=%s
                      AND status IN ('QUEUED','RETRY')
                      AND available_at<=now() AND attempts<max_attempts
                    ORDER BY priority DESC,created_at,job_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE worker_jobs AS job
                SET status='RUNNING',lease_owner=%s,
                    lease_expires_at=now()+(%s * interval '1 second'),
                    heartbeat_at=now(),attempts=job.attempts+1,
                    fencing_token=job.fencing_token+1,updated_at=now()
                FROM candidate
                WHERE job.job_id=candidate.job_id
                RETURNING job.job_id::text,job.tenant_id,job.subject_id,job.job_type,
                          job.payload::text,job.lease_owner,job.attempts,
                          job.fencing_token,job.lease_expires_at
                """,
                (tenant_id,subject_id,worker,lease_seconds),
            )
            row = cursor.fetchone()
            connection.commit()
            return None if row is None else self._lease(row)
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def heartbeat(self, context: TenantContext, lease: TenantJobLease, *, lease_seconds: int = 30) -> bool:
        tenant_id, subject_id = self._context(context)
        self._validate_lease_scope(tenant_id,subject_id,lease)
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 5 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be between 5 and 300")
        return self._lease_update(
            """
            UPDATE worker_jobs
            SET lease_expires_at=now()+(%s * interval '1 second'),
                heartbeat_at=now(),updated_at=now()
            WHERE job_id=%s AND tenant_id=%s AND subject_id=%s
              AND status='RUNNING' AND lease_owner=%s AND fencing_token=%s
              AND lease_expires_at>now()
            """,
            (lease_seconds,lease.job_id,tenant_id,subject_id,lease.worker_id,lease.fencing_token),
        )

    def complete(
        self,
        context: TenantContext,
        lease: TenantJobLease,
        *,
        result: Mapping[str, Any] | None = None,
    ) -> bool:
        tenant_id, subject_id = self._context(context)
        self._validate_lease_scope(tenant_id,subject_id,lease)
        result_json = None if result is None else self._json_object(result, "result")
        return self._lease_update(
            """
            UPDATE worker_jobs
            SET status='SUCCEEDED',result=%s::jsonb,lease_owner=NULL,
                lease_expires_at=NULL,updated_at=now()
            WHERE job_id=%s AND tenant_id=%s AND subject_id=%s
              AND status='RUNNING' AND lease_owner=%s AND fencing_token=%s
              AND lease_expires_at>now()
            """,
            (result_json,lease.job_id,tenant_id,subject_id,lease.worker_id,lease.fencing_token),
        )

    def fail(
        self,
        context: TenantContext,
        lease: TenantJobLease,
        *,
        error_code: str,
        retry_delay_seconds: int = 5,
    ) -> bool:
        tenant_id, subject_id = self._context(context)
        self._validate_lease_scope(tenant_id,subject_id,lease)
        if not isinstance(error_code, str) or not error_code.strip() or len(error_code) > 128:
            raise ValueError("error_code is invalid")
        if isinstance(retry_delay_seconds, bool) or not isinstance(retry_delay_seconds, int) or not 0 <= retry_delay_seconds <= 3600:
            raise ValueError("retry_delay_seconds is invalid")
        return self._lease_update(
            """
            UPDATE worker_jobs
            SET status=CASE WHEN attempts<max_attempts THEN 'RETRY' ELSE 'DEAD' END,
                available_at=now()+(%s * interval '1 second'),
                lease_owner=NULL,lease_expires_at=NULL,
                last_error_code=%s,updated_at=now()
            WHERE job_id=%s AND tenant_id=%s AND subject_id=%s
              AND status='RUNNING' AND lease_owner=%s AND fencing_token=%s
              AND lease_expires_at>now()
            """,
            (retry_delay_seconds,error_code.strip(),lease.job_id,tenant_id,subject_id,lease.worker_id,lease.fencing_token),
        )

    def _lease_update(self, query: str, params: tuple[Any, ...]) -> bool:
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(query,params)
            updated = cursor.rowcount == 1
            connection.commit()
            return updated
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    @staticmethod
    def _validate_lease_scope(tenant_id: str, subject_id: str, lease: TenantJobLease) -> None:
        if not isinstance(lease, TenantJobLease):
            raise TypeError("lease must be a TenantJobLease")
        if lease.tenant_id != tenant_id or lease.subject_id != subject_id:
            raise PermissionError("worker lease belongs to another tenant or subject")
