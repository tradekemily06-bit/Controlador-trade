"""Shared PostgreSQL storage for validated TradingView alert inbox events.

Only sanitized alert fields reach this adapter; webhook secrets and original
request payloads are intentionally excluded from the durable event record.
"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any, Callable

from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class PostgresTenantTradingViewAlertStorage:
    production_durable = True

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self._connection_factory = connection_factory
        self._schema_connection_factory = schema_connection_factory or connection_factory
        self._schema_initialized = False

    def initialize_schema(self) -> None:
        PostgresTenantStorage(
            self._connection_factory,
            schema_connection_factory=self._schema_connection_factory,
        ).initialize_schema()
        self._schema_initialized = True

    def _connection(self):
        if not self._schema_initialized:
            raise RuntimeError("PostgreSQL TradingView alert schema has not been initialized")
        return self._connection_factory()

    @staticmethod
    def _owner(owner: TenantContext) -> tuple[str, str]:
        context = require_tenant_context(owner)
        return context.tenant_id, context.subject_id

    @staticmethod
    def _timestamp(value: Any) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, str):
            return value
        raise RuntimeError("PostgreSQL returned an unsupported timestamp")

    def record_event(
        self, owner: TenantContext, connection_id: str,
        event: dict[str, Any], received_at: str,
    ) -> bool:
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        if not isinstance(event, dict):
            raise ValueError("sanitized event must be an object")
        required = ("event_id", "ticker", "interval", "action", "fired_at")
        if any(not isinstance(event.get(key), str) or not event[key] for key in required):
            raise ValueError("sanitized event identity is incomplete")
        encoded = json.dumps(event, separators=(",", ":"), allow_nan=False)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                INSERT INTO controlador_tenant_tradingview_alert_events
                    (tenant_id, subject_id, connection_id, event_id, ticker,
                     interval, action, price, fired_at, received_at, payload_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
                        %s::timestamptz, %s::timestamptz, %s::jsonb)
                ON CONFLICT (tenant_id, subject_id, connection_id, event_id)
                DO NOTHING
            """, (
                tenant_id, subject_id, connection_id, event["event_id"],
                event["ticker"], event["interval"], event["action"],
                event.get("price"), event["fired_at"], received_at, encoded,
            ))
            inserted = cursor.rowcount == 1
            connection.commit()
            return inserted
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def list_events(
        self, owner: TenantContext, connection_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT event_id, ticker, interval, action, price, fired_at, received_at
                FROM controlador_tenant_tradingview_alert_events
                WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                ORDER BY received_at DESC, event_id DESC
                LIMIT %s
            """, (tenant_id, subject_id, connection_id, limit))
            return [{
                "event_id": str(row[0]),
                "ticker": str(row[1]),
                "interval": str(row[2]),
                "action": str(row[3]),
                "price": None if row[4] is None else float(row[4]),
                "fired_at": self._timestamp(row[5]),
                "received_at": self._timestamp(row[6]),
            } for row in cursor.fetchall()]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
