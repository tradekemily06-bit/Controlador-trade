"""PostgreSQL adapter for the shared, append-only economic calendar.

Reads use the restricted application identity; inserts use a dedicated
calendar-ingester connection. This adapter never applies DDL or grants roles.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from analysis.economic_calendar import EconomicCalendarEvent


class PostgresEconomicCalendarStore:
    """Shared calendar store with separate read and insert-only identities."""

    TABLE = "controlador_economic_calendar_observations"
    durable_store_name = "POSTGRES_SHARED_APPEND_ONLY"

    def __init__(
        self,
        read_connection_factory: Callable[[], Any],
        ingest_connection_factory: Callable[[], Any],
    ) -> None:
        if not callable(read_connection_factory) or not callable(ingest_connection_factory):
            raise TypeError("calendar read and ingest connection factories are required")
        self._read_connection_factory = read_connection_factory
        self._ingest_connection_factory = ingest_connection_factory

    @staticmethod
    def _close(connection: Any, cursor: Any = None) -> None:
        if cursor is not None:
            cursor.close()
        connection.close()

    @staticmethod
    def _activate_role(cursor: Any, expected_role: str) -> None:
        if expected_role not in {"controlador_app", "controlador_calendar_ingester"}:
            raise PermissionError("unsupported economic calendar database role")
        # The application roles are NOLOGIN. The dedicated login must be a
        # member and explicitly SET ROLE; membership alone does not change
        # current_user when the login is NOINHERIT.
        cursor.execute(f"SET ROLE {expected_role}")

    @staticmethod
    def _verify_role(cursor: Any, expected_role: str) -> None:
        cursor.execute(
            """
            SELECT current_user, session_user,
                   active_role.rolsuper, active_role.rolbypassrls,
                   pg_has_role(session_user, %s, 'MEMBER'),
                   login_role.rolsuper, login_role.rolbypassrls
            FROM pg_roles AS active_role
            JOIN pg_roles AS login_role ON login_role.rolname = session_user
            WHERE active_role.rolname = current_user
            """,
            (expected_role,),
        )
        row = cursor.fetchone()
        if row is None:
            raise PermissionError("calendar database role could not be verified")
        (
            current_user, session_user, is_superuser, bypass_rls, is_member,
            login_is_superuser, login_bypasses_rls,
        ) = row
        if (
            current_user != expected_role
            or is_superuser is not False
            or bypass_rls is not False
            or login_is_superuser is not False
            or login_bypasses_rls is not False
            or (session_user != expected_role and is_member is not True)
        ):
            raise PermissionError("calendar connection is not using its restricted database role")

    def initialize_schema(self) -> None:
        """Verify the deployed schema and read policy; never run migrations."""
        connection = self._read_connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            self._activate_role(cursor, "controlador_app")
            self._verify_role(cursor, "controlador_app")
            cursor.execute(
                """
                SELECT c.relrowsecurity, c.relforcerowsecurity,
                       has_table_privilege(current_user, c.oid, 'SELECT')
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema()
                  AND c.relname = %s AND c.relkind = 'r'
                """,
                (self.TABLE,),
            )
            row = cursor.fetchone()
            if row != (True, True, True):
                raise RuntimeError("shared economic calendar schema or read-only RLS policy is not ready")
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_policies
                    WHERE schemaname = current_schema()
                      AND tablename = %s
                      AND policyname = 'economic_calendar_read'
                      AND cmd = 'SELECT'
                      AND roles @> ARRAY['controlador_app']::name[]
                )
                """,
                (self.TABLE,),
            )
            policy = cursor.fetchone()
            if policy is None or policy[0] is not True:
                raise RuntimeError("economic calendar read policy is missing")
            connection.rollback()
        except Exception:
            connection.rollback()
            raise
        finally:
            self._close(connection, cursor)

    def append_batch(self, events: list[EconomicCalendarEvent] | tuple[EconomicCalendarEvent, ...]) -> int:
        if not isinstance(events, (list, tuple)) or any(
            not isinstance(event, EconomicCalendarEvent) for event in events
        ):
            raise ValueError("events must be normalized economic calendar events")
        rows = [
            (
                event.source_id,
                event.source_event_id,
                event.observed_at.astimezone(timezone.utc).isoformat(),
                event.scheduled_at.astimezone(timezone.utc).isoformat() if event.scheduled_at is not None else None,
                event.scheduled_date.isoformat() if event.scheduled_date is not None else None,
                event.status.value,
                event.impact.value,
                json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
            for event in events
        ]
        if not rows:
            return 0
        connection = self._ingest_connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            self._activate_role(cursor, "controlador_calendar_ingester")
            self._verify_role(cursor, "controlador_calendar_ingester")
            cursor.executemany(
                """
                INSERT INTO controlador_economic_calendar_observations
                (source_id, source_event_id, observed_at, scheduled_at, scheduled_date,
                 status, impact, payload_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_id, source_event_id, observed_at) DO NOTHING
                """,
                rows,
            )
            inserted = max(int(cursor.rowcount), 0)
            connection.commit()
            return inserted
        except Exception:
            connection.rollback()
            raise
        finally:
            self._close(connection, cursor)

    @staticmethod
    def _utc_iso(value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("time range must use ISO-8601 timestamps") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("time range timestamps must include a timezone")
        return parsed.astimezone(timezone.utc).isoformat()

    def list_latest(self, *, start_at: str, end_at: str, limit: int = 500) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValueError("limit must be between 1 and 5000")
        start, end = self._utc_iso(start_at), self._utc_iso(end_at)
        if start > end:
            raise ValueError("a valid inclusive time range is required")
        connection = self._read_connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            self._activate_role(cursor, "controlador_app")
            self._verify_role(cursor, "controlador_app")
            cursor.execute(
                """
                SELECT current.payload_json
                FROM controlador_economic_calendar_observations AS current
                WHERE (
                    (current.scheduled_at IS NOT NULL AND current.scheduled_at <> ''
                     AND current.scheduled_at >= %s AND current.scheduled_at <= %s)
                    OR
                    (current.scheduled_date IS NOT NULL
                     AND current.scheduled_date >= %s AND current.scheduled_date <= %s)
                )
                AND current.observed_at = (
                    SELECT MAX(previous.observed_at)
                    FROM controlador_economic_calendar_observations AS previous
                    WHERE previous.source_id = current.source_id
                      AND previous.source_event_id = current.source_event_id
                )
                ORDER BY COALESCE(NULLIF(current.scheduled_at, ''), current.scheduled_date) ASC,
                         current.source_id ASC
                LIMIT %s
                """,
                (start, end, start[:10], end[:10], limit),
            )
            return [json.loads(row[0]) for row in cursor.fetchall()]
        finally:
            self._close(connection, cursor)
