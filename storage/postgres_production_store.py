from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any


class PostgresProductionStore:
    """PostgreSQL implementation of the tenant-scoped ProductionStore contract.

    The adapter intentionally does not create or migrate schema at runtime.
    Apply the reviewed SQL migration with a separate deployment/migration role.
    The application role must not be a superuser and must not have BYPASSRLS.
    """

    _MAX_LIMIT = 1000

    def __init__(
        self,
        dsn: str | None = None,
        *,
        connect_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.dsn = (dsn if dsn is not None else os.environ.get("CONTROLADOR_POSTGRES_DSN", "")).strip()
        if not self.dsn and connect_factory is None:
            raise ValueError("CONTROLADOR_POSTGRES_DSN is required")
        self._connect_factory = connect_factory

    def _connect(self):
        if self._connect_factory is not None:
            return self._connect_factory(self.dsn)
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on deployment extra
            raise RuntimeError(
                "PostgreSQL storage requires the optional dependency in requirements-storage.txt"
            ) from exc
        return psycopg.connect(self.dsn)

    @staticmethod
    def _tenant(tenant_id: str) -> str:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id is required")
        tenant = tenant_id.strip()
        if len(tenant) > 255:
            raise ValueError("tenant_id exceeds 255 characters")
        return tenant

    @staticmethod
    def _record_id(record_id: str) -> str:
        if not isinstance(record_id, str) or not record_id.strip():
            raise ValueError("record_id is required")
        value = record_id.strip()
        if len(value) > 255:
            raise ValueError("record_id exceeds 255 characters")
        return value

    @classmethod
    def _limit(cls, limit: int) -> int:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= cls._MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {cls._MAX_LIMIT}")
        return limit

    @classmethod
    def _payload(cls, record: dict[str, Any]) -> tuple[str, str]:
        if not isinstance(record, dict):
            raise ValueError("record must be an object")
        record_id = record.get("record_id", record.get("decision_id"))
        normalized_id = cls._record_id(record_id)
        try:
            encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("record must contain valid JSON values") from exc
        return normalized_id, encoded

    @staticmethod
    def _decode(payload: str | dict[str, Any]) -> dict[str, Any]:
        value = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(value, dict):
            raise RuntimeError("PostgreSQL record payload is not a JSON object")
        return value

    def _tenant_cursor(self, connection: Any, tenant_id: str):
        cursor = connection.cursor()
        # Transaction-local setting is consumed by the table's forced RLS policy.
        cursor.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
        return cursor

    def save(self, record: dict[str, Any], *, tenant_id: str) -> None:
        tenant = self._tenant(tenant_id)
        record_id, payload = self._payload(record)
        with self._connect() as connection:
            with self._tenant_cursor(connection, tenant) as cursor:
                cursor.execute(
                    """
                    INSERT INTO public.ecosystem_records (tenant_id, record_id, payload)
                    VALUES (%s, %s, %s::jsonb)
                    ON CONFLICT (tenant_id, record_id)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()
                    """,
                    (tenant, record_id, payload),
                )

    def load(self, record_id: str, *, tenant_id: str) -> dict[str, Any] | None:
        tenant = self._tenant(tenant_id)
        normalized_id = self._record_id(record_id)
        with self._connect() as connection:
            with self._tenant_cursor(connection, tenant) as cursor:
                cursor.execute(
                    """
                    SELECT payload::text
                    FROM public.ecosystem_records
                    WHERE tenant_id = %s AND record_id = %s
                    """,
                    (tenant, normalized_id),
                )
                row = cursor.fetchone()
        return None if row is None else self._decode(row[0])

    def list(self, *, tenant_id: str, limit: int = 100) -> list[dict[str, Any]]:
        tenant = self._tenant(tenant_id)
        bounded_limit = self._limit(limit)
        with self._connect() as connection:
            with self._tenant_cursor(connection, tenant) as cursor:
                cursor.execute(
                    """
                    SELECT payload::text
                    FROM public.ecosystem_records
                    WHERE tenant_id = %s
                    ORDER BY updated_at DESC, record_id ASC
                    LIMIT %s
                    """,
                    (tenant, bounded_limit),
                )
                rows = cursor.fetchall()
        return [self._decode(row[0]) for row in rows]
