from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum
from typing import Any

from saas.contracts import TenantContext


class IntentState(str, Enum):
    RESERVED = "RESERVED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    RECONCILED_EXECUTED = "RECONCILED_EXECUTED"
    RECONCILED_NOT_EXECUTED = "RECONCILED_NOT_EXECUTED"


@dataclass(frozen=True)
class ExecutionIntent:
    request_id: str
    idempotency_key: str
    payload_sha256: str
    provider: str
    state: IntentState
    external_id: str | None


class PostgresExecutionIntentLedger:
    """Durable tenant-scoped idempotency and reconciliation ledger.

    This records intent and outcomes only. It does not submit or retry broker,
    payment, or other external operations.
    """

    _TRANSITIONS = {
        IntentState.RESERVED: {IntentState.ACCEPTED, IntentState.REJECTED, IntentState.UNKNOWN},
        IntentState.UNKNOWN: {IntentState.RECONCILED_EXECUTED, IntentState.RECONCILED_NOT_EXECUTED},
    }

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
            raise RuntimeError("Install requirements-storage.txt to use PostgreSQL execution ledger") from exc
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
    def _details(value: dict[str, Any]) -> str:
        if not isinstance(value, dict):
            raise ValueError("details must be an object")
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("details must contain valid JSON values") from exc

    @staticmethod
    def _set_tenant(connection: Any, tenant_id: str):
        cursor = connection.cursor()
        cursor.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
        return cursor

    @staticmethod
    def _record(row) -> ExecutionIntent:
        return ExecutionIntent(
            request_id=str(row[0]),
            idempotency_key=str(row[1]),
            payload_sha256=str(row[2]),
            provider=str(row[3]),
            state=IntentState(row[4]),
            external_id=str(row[5]) if row[5] is not None else None,
        )

    def reserve(
        self,
        context: TenantContext,
        *,
        request_id: str,
        idempotency_key: str,
        payload_sha256: str,
        provider: str,
    ) -> ExecutionIntent:
        tenant = self._tenant(context)
        request = self._text(request_id, "request_id")
        key = self._text(idempotency_key, "idempotency_key")
        digest = self._text(payload_sha256, "payload_sha256", 64).lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("payload_sha256 must be a 64-character SHA-256 hex digest")
        provider_name = self._text(provider, "provider", 128)

        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    INSERT INTO public.execution_intents
                        (tenant_id, request_id, idempotency_key, payload_sha256, provider, state)
                    VALUES (%s, %s, %s, %s, %s, 'RESERVED')
                    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                    RETURNING request_id, idempotency_key, payload_sha256, provider, state, external_id
                    """,
                    (tenant, request, key, digest, provider_name),
                )
                row = cursor.fetchone()
                created = row is not None
                if row is None:
                    cursor.execute(
                        """
                        SELECT request_id, idempotency_key, payload_sha256, provider, state, external_id
                        FROM public.execution_intents
                        WHERE tenant_id = %s AND idempotency_key = %s
                        FOR UPDATE
                        """,
                        (tenant, key),
                    )
                    row = cursor.fetchone()
                if row is None:
                    raise RuntimeError("idempotency reservation could not be resolved")
                record = self._record(row)
                if record.payload_sha256 != digest or record.provider != provider_name:
                    raise ValueError("idempotency key already belongs to a different payload or provider")
                if created:
                    cursor.execute(
                        """
                        INSERT INTO public.execution_intent_events
                            (tenant_id, request_id, event_type, state, details)
                        VALUES (%s, %s, 'RESERVED', 'RESERVED', '{}'::jsonb)
                        """,
                        (tenant, request),
                    )
                return record

    def transition(
        self,
        context: TenantContext,
        *,
        request_id: str,
        target: IntentState,
        details: dict[str, Any] | None = None,
        external_id: str | None = None,
    ) -> ExecutionIntent:
        tenant = self._tenant(context)
        request = self._text(request_id, "request_id")
        if not isinstance(target, IntentState):
            raise ValueError("target must be an IntentState")
        encoded_details = self._details({} if details is None else details)
        external = self._text(external_id, "external_id") if external_id is not None else None
        if target is IntentState.RECONCILED_EXECUTED and external is None:
            raise ValueError("RECONCILED_EXECUTED requires external_id")

        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    SELECT request_id, idempotency_key, payload_sha256, provider, state, external_id
                    FROM public.execution_intents
                    WHERE tenant_id = %s AND request_id = %s
                    FOR UPDATE
                    """,
                    (tenant, request),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError("execution intent was not found in this tenant")
                current = self._record(row)
                if current.state is target:
                    return current
                if target not in self._TRANSITIONS.get(current.state, set()):
                    raise ValueError(f"invalid execution intent transition: {current.state.value} -> {target.value}")

                cursor.execute(
                    """
                    UPDATE public.execution_intents
                    SET state = %s, external_id = COALESCE(%s, external_id),
                        updated_at = now()
                    WHERE tenant_id = %s AND request_id = %s AND state = %s
                    """,
                    (target.value, external, tenant, request, current.state.value),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("execution intent changed concurrently; reload before retry")
                cursor.execute(
                    """
                    INSERT INTO public.execution_intent_events
                        (tenant_id, request_id, event_type, state, details)
                    VALUES (%s, %s, %s, %s, %s::jsonb)
                    """,
                    (tenant, request, target.value, target.value, encoded_details),
                )
                return ExecutionIntent(
                    request_id=current.request_id,
                    idempotency_key=current.idempotency_key,
                    payload_sha256=current.payload_sha256,
                    provider=current.provider,
                    state=target,
                    external_id=external or current.external_id,
                )

    def get(self, context: TenantContext, *, request_id: str) -> ExecutionIntent | None:
        tenant = self._tenant(context)
        request = self._text(request_id, "request_id")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    SELECT request_id, idempotency_key, payload_sha256, provider, state, external_id
                    FROM public.execution_intents
                    WHERE tenant_id = %s AND request_id = %s
                    """,
                    (tenant, request),
                )
                row = cursor.fetchone()
        return None if row is None else self._record(row)

    def unresolved(self, context: TenantContext, *, limit: int = 100) -> list[ExecutionIntent]:
        tenant = self._tenant(context)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._connect() as connection:
            with self._set_tenant(connection, tenant) as cursor:
                cursor.execute(
                    """
                    SELECT request_id, idempotency_key, payload_sha256, provider, state, external_id
                    FROM public.execution_intents
                    WHERE tenant_id = %s AND state IN ('RESERVED', 'UNKNOWN')
                    ORDER BY created_at ASC
                    LIMIT %s
                    """,
                    (tenant, limit),
                )
                rows = cursor.fetchall()
        return [self._record(row) for row in rows]
