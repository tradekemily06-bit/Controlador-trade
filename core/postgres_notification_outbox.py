from __future__ import annotations

"""Shared system-level PostgreSQL outbox; deliberately not tenant-attributed."""

import json
import math
import uuid
from time import time
from typing import Any, Mapping

from core.notification_outbox import (
    NotificationDispatchResult,
    NotificationOutboxItem,
    NotificationSink,
    _finite_number,
    redact_delivery_error,
)
from security.postgres_tenant_storage import PostgresTenantStorage


class PostgresPersistentNotificationOutbox:
    production_durable = True

    def __init__(
        self,
        connection_factory,
        *,
        max_attempts: int = 8,
        base_backoff_seconds: float = 5.0,
        max_backoff_seconds: float = 900.0,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        base = _finite_number(base_backoff_seconds, "base_backoff_seconds")
        maximum = _finite_number(max_backoff_seconds, "max_backoff_seconds")
        if base <= 0 or maximum < base:
            raise ValueError("invalid notification retry backoff")
        self.connection_factory = connection_factory
        self.max_attempts = max_attempts
        self.base_backoff_seconds = base
        self.max_backoff_seconds = maximum
        self._ready = False
        self.initialize_schema()

    def initialize_schema(self) -> None:
        PostgresTenantStorage(self.connection_factory).initialize_schema()
        self._ready = True

    def _connect(self):
        if not self._ready:
            raise RuntimeError("system notification outbox schema is not initialized")
        return self.connection_factory()

    def enqueue(self, idempotency_key: str, payload: Mapping[str, Any], *, now: float | None = None) -> bool:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key is required")
        if not isinstance(payload, Mapping):
            raise ValueError("payload must be a mapping")
        try:
            encoded = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("notification payload must contain finite JSON values only") from exc
        current = time() if now is None else _finite_number(now, "now")
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO controlador_system_notification_outbox
                    (idempotency_key,payload_json,status,attempts,available_at,created_at)
                VALUES (%s,%s::jsonb,'PENDING',0,%s,%s)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (idempotency_key.strip(), encoded, current, current),
            )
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

    def claim_due(
        self, *, limit: int = 50, now: float | None = None, lease_seconds: float = 60.0
    ) -> tuple[NotificationOutboxItem, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        lease = _finite_number(lease_seconds, "lease_seconds")
        if lease <= 0 or lease > 3600:
            raise ValueError("lease_seconds must be between 0 and 3600")
        current = time() if now is None else _finite_number(now, "now")
        connection = self._connect()
        cursor = None
        claimed: list[NotificationOutboxItem] = []
        try:
            cursor = connection.cursor()
            cursor.execute("BEGIN")
            cursor.execute(
                """
                UPDATE controlador_system_notification_outbox
                SET status='DEAD',lease_until=NULL,lease_token=NULL,
                    last_error='delivery lease expired; retry budget exhausted'
                WHERE status='IN_FLIGHT' AND lease_until<=%s AND attempts>=%s
                """,
                (current, self.max_attempts),
            )
            cursor.execute(
                """
                SELECT idempotency_key,payload_json,attempts
                FROM controlador_system_notification_outbox
                WHERE (status='PENDING' AND available_at<=%s)
                   OR (status='IN_FLIGHT' AND lease_until<=%s)
                ORDER BY created_at,idempotency_key
                FOR UPDATE SKIP LOCKED LIMIT %s
                """,
                (current, current, limit),
            )
            rows = cursor.fetchall()
            for key, payload, attempts in rows:
                token = uuid.uuid4().hex
                next_attempt = int(attempts) + 1
                cursor.execute(
                    """
                    UPDATE controlador_system_notification_outbox
                    SET status='IN_FLIGHT',attempts=%s,lease_until=%s,lease_token=%s,last_error=NULL
                    WHERE idempotency_key=%s
                    """,
                    (next_attempt, current + lease, token, key),
                )
                if isinstance(payload, str):
                    payload = json.loads(payload)
                claimed.append(NotificationOutboxItem(
                    idempotency_key=str(key), payload=dict(payload),
                    attempts=next_attempt, lease_token=token,
                ))
            connection.commit()
            return tuple(claimed)
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def mark_delivered(self, idempotency_key: str, lease_token: str, *, now: float | None = None) -> bool:
        current = time() if now is None else _finite_number(now, "now")
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_system_notification_outbox
                SET status='DELIVERED',delivered_at=%s,lease_until=NULL,lease_token=NULL,last_error=NULL
                WHERE idempotency_key=%s AND status='IN_FLIGHT' AND lease_token=%s AND lease_until>%s
                """,
                (current, idempotency_key, lease_token, current),
            )
            changed = cursor.rowcount == 1
            connection.commit()
            return changed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def mark_failed(self, idempotency_key: str, lease_token: str, error: str, *, now: float | None = None) -> str:
        current = time() if now is None else _finite_number(now, "now")
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT attempts FROM controlador_system_notification_outbox
                WHERE idempotency_key=%s AND status='IN_FLIGHT' AND lease_token=%s AND lease_until>%s
                FOR UPDATE
                """,
                (idempotency_key, lease_token, current),
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError("notification is not currently in flight")
            attempts = int(row[0])
            if attempts >= self.max_attempts:
                status, available = "DEAD", current
            else:
                status = "PENDING"
                delay = min(self.base_backoff_seconds * (2 ** max(0, attempts - 1)), self.max_backoff_seconds)
                available = current + delay
            cursor.execute(
                """
                UPDATE controlador_system_notification_outbox
                SET status=%s,available_at=%s,lease_until=NULL,lease_token=NULL,last_error=%s
                WHERE idempotency_key=%s AND status='IN_FLIGHT' AND lease_token=%s AND lease_until>%s
                """,
                (status, available, redact_delivery_error(error), idempotency_key, lease_token, current),
            )
            if cursor.rowcount != 1:
                raise ValueError("notification lease ownership was lost")
            connection.commit()
            return status
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def dispatch_due(
        self, sink: NotificationSink, *, limit: int = 50, now: float | None = None,
        lease_seconds: float = 60.0
    ) -> NotificationDispatchResult:
        if not callable(getattr(sink, "deliver", None)):
            raise ValueError("sink must provide deliver(idempotency_key, payload)")
        claimed = self.claim_due(limit=limit, now=now, lease_seconds=lease_seconds)
        delivered = retried = dead = 0
        for item in claimed:
            try:
                sink.deliver(item.idempotency_key, item.payload)
            except Exception as exc:
                try:
                    status = self.mark_failed(item.idempotency_key, item.lease_token, str(exc), now=now)
                except ValueError:
                    continue
                if status == "DEAD":
                    dead += 1
                else:
                    retried += 1
            else:
                if self.mark_delivered(item.idempotency_key, item.lease_token, now=now):
                    delivered += 1
        return NotificationDispatchResult(len(claimed), delivered, retried, dead)

    def status_counts(self) -> dict[str, int]:
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT status,COUNT(*) FROM controlador_system_notification_outbox GROUP BY status"
            )
            rows = cursor.fetchall()
            counts = {"PENDING": 0, "IN_FLIGHT": 0, "DELIVERED": 0, "DEAD": 0}
            counts.update({str(status): int(total) for status, total in rows})
            return counts
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
