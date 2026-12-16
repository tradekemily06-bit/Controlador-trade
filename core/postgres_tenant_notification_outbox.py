from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from security.tenant_context import TenantContext


def _notification_content(value: Mapping[str, Any]) -> dict[str, Any]:
    """Compare business payloads while ignoring the server-generated publish timestamp."""
    return {str(key): item for key, item in value.items() if key != "_published_at"}


def _finite(value: Any, field: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{field} must be a finite number") from None
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError(f"{field} must be finite" + (" and positive" if positive else ""))
    return result


@dataclass(frozen=True)
class PostgresTenantOutboxItem:
    idempotency_key: str
    tenant_id: str
    subject_id: str
    notification_id: str
    payload: dict[str, Any]
    attempts: int
    lease_token: str


@dataclass(frozen=True)
class PostgresTenantOutboxDispatchResult:
    claimed: int
    provider_accepted: int
    retried: int
    dead_lettered: int

    @property
    def delivered(self) -> int:
        """Backward-compatible alias; this counts provider acceptance only."""
        return self.provider_accepted


class TenantNotificationSink(Protocol):
    def deliver(self, idempotency_key: str, recipient: Mapping[str, str],
                payload: Mapping[str, Any]) -> None: ...


class PostgresTenantNotificationOutbox:
    """Shared PostgreSQL tenant inbox/outbox with SKIP LOCKED claims and fencing.

    Inbox append and outbox insert commit together. Claims are safe across
    independent workers/hosts; delivery is at-least-once and sinks must
    deduplicate by the deterministic idempotency key.
    """

    def __init__(self, connection_factory, *, max_attempts: int = 8,
                 base_backoff_seconds: float = 5.0,
                 max_backoff_seconds: float = 900.0,
                 schema_connection_factory=None) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 100:
            raise ValueError("max_attempts must be between 1 and 100")
        base = _finite(base_backoff_seconds, "base_backoff_seconds", positive=True)
        maximum = _finite(max_backoff_seconds, "max_backoff_seconds", positive=True)
        if maximum < base or maximum > 86400:
            raise ValueError("invalid retry backoff")
        self.connection_factory = connection_factory
        self.schema_connection_factory = schema_connection_factory or connection_factory
        self.max_attempts = max_attempts
        self.base_backoff_seconds = base
        self.max_backoff_seconds = maximum

    @staticmethod
    def _scope(context: TenantContext) -> tuple[str, str]:
        if not isinstance(context, TenantContext):
            raise PermissionError("trusted tenant context is required")
        return context.tenant_id, context.subject_id

    @staticmethod
    def _encode(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    @staticmethod
    def _decode(value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value

    @staticmethod
    def _idempotency_key(tenant_id: str, subject_id: str, notification_id: str) -> str:
        raw = json.dumps([tenant_id, subject_id, notification_id], separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def initialize_schema(self) -> None:
        from security.postgres_tenant_storage import PostgresTenantStorage
        PostgresTenantStorage(
            self.connection_factory,
            schema_connection_factory=self.schema_connection_factory,
        ).initialize_schema()

    def _connection(self):
        return self.connection_factory()

    def publish(self, context: TenantContext, notification: Mapping[str, Any],
                *, inbox_key: str = "ecosystem:notifications",
                inbox_limit: int = 500, now: float | None = None) -> bool:
        tenant_id, subject_id = self._scope(context)
        if not isinstance(notification, Mapping):
            raise ValueError("notification must be an object")
        notification_id = notification.get("notification_id")
        if not isinstance(notification_id, str) or not notification_id.strip() or len(notification_id) > 256:
            raise ValueError("notification_id is required")
        if not isinstance(inbox_key, str) or not inbox_key or len(inbox_key.strip()) > 200:
            raise ValueError("inbox_key is invalid")
        if isinstance(inbox_limit, bool) or not isinstance(inbox_limit, int) or not 1 <= inbox_limit <= 2000:
            raise ValueError("inbox_limit must be between 1 and 2000")
        current = time.time() if now is None else _finite(now, "now")
        persisted_notification = dict(notification)
        persisted_notification.setdefault("_published_at", current)
        encoded = self._encode(persisted_notification)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{tenant_id}\\x1f{subject_id}\\x1finbox:{inbox_key.strip()}",),
            )
            cursor.execute(
                "SELECT value_json FROM controlador_tenant_state "
                "WHERE tenant_id=%s AND subject_id=%s AND key=%s FOR UPDATE",
                (tenant_id, subject_id, inbox_key.strip()),
            )
            row = cursor.fetchone()
            inbox = [] if row is None else self._decode(row[0])
            if not isinstance(inbox, list) or any(not isinstance(item, dict) for item in inbox):
                raise ValueError("stored tenant inbox has invalid shape")
            cursor.execute(
                "SELECT payload_json FROM controlador_tenant_notification_outbox "
                "WHERE tenant_id=%s AND subject_id=%s AND notification_id=%s",
                (tenant_id, subject_id, notification_id),
            )
            queued_row = cursor.fetchone()
            existing_inbox = next(
                (item for item in inbox if item.get("notification_id") == notification_id),
                None,
            )
            existing_payloads = []
            if queued_row is not None:
                existing_payloads.append(self._decode(queued_row[0]))
            if existing_inbox is not None:
                existing_payloads.append(existing_inbox)
            if existing_payloads:
                requested_content = _notification_content(persisted_notification)
                if any(
                    _notification_content(existing) != requested_content
                    for existing in existing_payloads
                ):
                    raise ValueError(
                        "notification_id already exists with different content"
                    )
                connection.rollback()
                return False
            inbox.append(json.loads(encoded))
            cursor.execute(
                """
                INSERT INTO controlador_tenant_state (tenant_id, subject_id, key, value_json)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (tenant_id, subject_id, key) DO UPDATE SET
                    value_json=EXCLUDED.value_json, updated_at=CURRENT_TIMESTAMP
                """,
                (tenant_id, subject_id, inbox_key.strip(), self._encode(inbox[-inbox_limit:])),
            )
            cursor.execute(
                """
                INSERT INTO controlador_tenant_notification_outbox
                    (tenant_id, subject_id, notification_id, payload_json, status,
                     attempts, available_at, created_at)
                VALUES (%s, %s, %s, %s::jsonb, 'PENDING', 0, %s, %s)
                """,
                (tenant_id, subject_id, notification_id, encoded, current, current),
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def claim_due(self, *, limit: int = 50, now: float | None = None,
                  lease_seconds: float = 60.0) -> tuple[PostgresTenantOutboxItem, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("claim limit must be between 1 and 1000")
        current = time.time() if now is None else _finite(now, "now")
        lease = _finite(lease_seconds, "lease_seconds", positive=True)
        if lease > 3600:
            raise ValueError("lease_seconds exceeds one hour")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_tenant_notification_outbox
                SET status='DEAD', lease_until=NULL, lease_token=NULL,
                    last_error='delivery lease expired; retry budget exhausted'
                WHERE status='IN_FLIGHT' AND lease_until <= %s AND attempts >= %s
                """,
                (current, self.max_attempts),
            )
            cursor.execute(
                """
                WITH due AS (
                    SELECT tenant_id, subject_id, notification_id
                    FROM controlador_tenant_notification_outbox
                    WHERE (status='PENDING' AND available_at <= %s)
                       OR (status='IN_FLIGHT' AND lease_until <= %s)
                    ORDER BY created_at, tenant_id, subject_id, notification_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                UPDATE controlador_tenant_notification_outbox AS target
                SET status='IN_FLIGHT', attempts=target.attempts + 1,
                    lease_until=%s, lease_token=gen_random_uuid()::text, last_error=NULL
                FROM due
                WHERE target.tenant_id=due.tenant_id
                  AND target.subject_id=due.subject_id
                  AND target.notification_id=due.notification_id
                RETURNING target.tenant_id, target.subject_id, target.notification_id,
                          target.payload_json, target.attempts, target.lease_token
                """,
                (current, current, limit, current + lease),
            )
            rows = cursor.fetchall()
            connection.commit()
            items = []
            for row in rows:
                tenant_id, subject_id, notification_id, payload, attempts, token = row
                items.append(PostgresTenantOutboxItem(
                    idempotency_key=self._idempotency_key(str(tenant_id), str(subject_id), str(notification_id)),
                    tenant_id=str(tenant_id), subject_id=str(subject_id),
                    notification_id=str(notification_id), payload=self._decode(payload),
                    attempts=int(attempts), lease_token=str(token),
                ))
            return tuple(items)
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def renew_lease(self, item: PostgresTenantOutboxItem, *, lease_seconds: float,
                    now: float | None = None) -> bool:
        """Extend only a still-live lease owned by this exact fencing token."""
        current = time.time() if now is None else _finite(now, "now")
        lease = _finite(lease_seconds, "lease_seconds", positive=True)
        if lease > 3600:
            raise ValueError("lease_seconds exceeds one hour")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_tenant_notification_outbox
                SET lease_until=GREATEST(lease_until, %s)
                WHERE tenant_id=%s AND subject_id=%s AND notification_id=%s
                  AND status='IN_FLIGHT' AND lease_token=%s AND lease_until > %s
                """,
                (current + lease, item.tenant_id, item.subject_id,
                 item.notification_id, item.lease_token, current),
            )
            renewed = cursor.rowcount == 1
            connection.commit()
            return renewed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def mark_provider_accepted(self, item: PostgresTenantOutboxItem, *, now: float | None = None) -> bool:
        current = time.time() if now is None else _finite(now, "now")
        return self._finish(item, status="PROVIDER_ACCEPTED", now=current)

    def mark_delivered(self, item: PostgresTenantOutboxItem, *, now: float | None = None) -> bool:
        """Backward-compatible alias; it records provider acceptance, not device receipt."""
        return self.mark_provider_accepted(item, now=now)

    def _finish(self, item: PostgresTenantOutboxItem, *, status: str, now: float) -> bool:
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_tenant_notification_outbox
                SET status=%s, provider_accepted_at=%s, lease_until=NULL, lease_token=NULL, last_error=NULL
                WHERE tenant_id=%s AND subject_id=%s AND notification_id=%s
                  AND status='IN_FLIGHT' AND lease_token=%s AND lease_until > %s
                """,
                (status, now if status in {"PROVIDER_ACCEPTED", "DELIVERED"} else None, item.tenant_id,
                 item.subject_id, item.notification_id, item.lease_token, now),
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

    def mark_failed(self, item: PostgresTenantOutboxItem, error: object,
                    *, now: float | None = None) -> str:
        current = time.time() if now is None else _finite(now, "now")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT attempts FROM controlador_tenant_notification_outbox
                WHERE tenant_id=%s AND subject_id=%s AND notification_id=%s
                  AND status='IN_FLIGHT' AND lease_token=%s AND lease_until > %s
                FOR UPDATE
                """,
                (item.tenant_id, item.subject_id, item.notification_id, item.lease_token, current),
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError("tenant notification lease ownership was lost")
            attempts = int(row[0])
            status = "DEAD" if attempts >= self.max_attempts else "PENDING"
            delay = min(self.base_backoff_seconds * (2 ** max(0, attempts - 1)), self.max_backoff_seconds)
            # Persist exception class only; provider text may contain secrets or PII.
            cursor.execute(
                """
                UPDATE controlador_tenant_notification_outbox
                SET status=%s, available_at=%s, lease_until=NULL, lease_token=NULL, last_error=%s
                WHERE tenant_id=%s AND subject_id=%s AND notification_id=%s
                  AND status='IN_FLIGHT' AND lease_token=%s AND lease_until > %s
                """,
                (status, current if status == "DEAD" else current + delay,
                 type(error).__name__, item.tenant_id, item.subject_id,
                 item.notification_id, item.lease_token, current),
            )
            if cursor.rowcount != 1:
                raise ValueError("tenant notification lease ownership was lost")
            connection.commit()
            return status
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def dispatch_due(self, sink: TenantNotificationSink, *, limit: int = 50,
                     now: float | None = None, lease_seconds: float = 60.0) -> PostgresTenantOutboxDispatchResult:
        if not callable(getattr(sink, "deliver", None)):
            raise ValueError("tenant sink must implement deliver")
        deterministic_clock = now is not None
        claim_time = time.time() if now is None else _finite(now, "now")
        items = self.claim_due(limit=limit, now=claim_time, lease_seconds=lease_seconds)
        delivered = retried = dead = 0
        for item in items:
            recipient = {"tenant_id": item.tenant_id, "subject_id": item.subject_id}
            heartbeat_stop = threading.Event()
            heartbeat_thread = None
            if not deterministic_clock:
                interval = max(0.25, min(float(lease_seconds) / 3.0, 30.0))

                def renew_while_delivering(claimed_item=item):
                    while not heartbeat_stop.wait(interval):
                        try:
                            if not self.renew_lease(claimed_item, lease_seconds=lease_seconds):
                                return
                        except Exception:
                            # Fenced completion below fails closed if renewal fails.
                            return

                heartbeat_thread = threading.Thread(
                    target=renew_while_delivering,
                    name="tenant-notification-lease-renewal",
                    daemon=True,
                )
                heartbeat_thread.start()
            try:
                sink.deliver(item.idempotency_key, recipient, item.payload)
            except Exception as exc:
                heartbeat_stop.set()
                if heartbeat_thread is not None:
                    heartbeat_thread.join(timeout=max(1.0, min(float(lease_seconds), 30.0)))
                try:
                    status = self.mark_failed(
                        item, exc, now=claim_time if deterministic_clock else time.time()
                    )
                except ValueError:
                    continue
                if status == "DEAD":
                    dead += 1
                else:
                    retried += 1
            else:
                heartbeat_stop.set()
                if heartbeat_thread is not None:
                    heartbeat_thread.join(timeout=max(1.0, min(float(lease_seconds), 30.0)))
                receipt_time = claim_time if deterministic_clock else time.time()
                if self.mark_provider_accepted(item, now=receipt_time):
                    delivered += 1
        return PostgresTenantOutboxDispatchResult(len(items), delivered, retried, dead)

    def status_counts(self, context: TenantContext | None = None) -> dict[str, int]:
        sql = "SELECT status, COUNT(*) FROM controlador_tenant_notification_outbox"
        params: tuple[Any, ...] = ()
        if context is not None:
            tenant_id, subject_id = self._scope(context)
            sql += " WHERE tenant_id=%s AND subject_id=%s"
            params = (tenant_id, subject_id)
        sql += " GROUP BY status"
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()
            counts = {"PENDING": 0, "IN_FLIGHT": 0, "PROVIDER_ACCEPTED": 0, "DELIVERED": 0, "DEAD": 0}
            counts.update({str(status): int(total) for status, total in rows})
            return counts
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
