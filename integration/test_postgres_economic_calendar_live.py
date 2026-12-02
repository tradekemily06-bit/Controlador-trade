from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")

from analysis.economic_calendar import EconomicCalendarEvent, CalendarImpact, CalendarStatus
from integration.postgres_economic_calendar_store import PostgresEconomicCalendarStore


APP_DSN = os.getenv("CONTROLADOR_TEST_CALENDAR_APP_DSN", "")
INGEST_DSN = os.getenv("CONTROLADOR_TEST_CALENDAR_INGEST_DSN", "")


@unittest.skipUnless(APP_DSN and INGEST_DSN, "restricted PostgreSQL calendar DSNs are not configured")
class PostgresEconomicCalendarLiveTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresEconomicCalendarStore(
            lambda: psycopg.connect(APP_DSN),
            lambda: psycopg.connect(INGEST_DSN),
        )
        self.store.initialize_schema()

    def _event(
        self, suffix: str, observed_second: int = 1,
        status: CalendarStatus = CalendarStatus.SCHEDULED,
        observed_at: datetime | None = None,
    ) -> EconomicCalendarEvent:
        return EconomicCalendarEvent(
            source_id="calendar-ci",
            source_event_id=f"event-{suffix}",
            source_url="https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
            source_tier="OFFICIAL_PRIMARY",
            title="FOMC policy decision",
            country_code="US",
            currency="USD",
            scheduled_at=datetime(2026, 12, 16, 19, 0, tzinfo=timezone.utc),
            observed_at=observed_at or datetime(2026, 12, 2, 12, 0, observed_second, tzinfo=timezone.utc),
            impact=CalendarImpact.HIGH,
            status=status,
        )

    def test_restricted_roles_can_insert_and_read_but_ingester_cannot_mutate(self):
        event = self._event("restricted")
        self.assertEqual(self.store.append_batch([event]), 1)
        self.assertEqual(self.store.append_batch([event]), 0)
        records = self.store.list_latest(
            start_at="2026-12-16T00:00:00Z",
            end_at="2026-12-17T00:00:00Z",
        )
        matching = [item for item in records if item.get("source_event_id") == event.source_event_id]
        self.assertEqual(len(matching), 1)

        connection = psycopg.connect(INGEST_DSN)
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE controlador_calendar_ingester")
                # Idempotent ON CONFLICT needs visibility of the unique key,
                # but the ingest role must not read event payloads or mutate rows.
                cursor.execute(
                    "SELECT source_id, source_event_id, observed_at "
                    "FROM controlador_economic_calendar_observations LIMIT 1"
                )
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    cursor.execute(
                        "SELECT payload_json FROM controlador_economic_calendar_observations LIMIT 1"
                    )
                # PostgreSQL marks the transaction aborted after a privilege error.
                # Roll back, then re-establish the restricted role before testing UPDATE.
                connection.rollback()
                cursor.execute("SET ROLE controlador_calendar_ingester")
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    cursor.execute(
                        "UPDATE controlador_economic_calendar_observations "
                        "SET status='CANCELLED' WHERE source_id=%s AND source_event_id=%s",
                        (event.source_id, event.source_event_id),
                    )
            connection.rollback()
        finally:
            connection.close()

    def test_revision_is_append_only_and_latest_observation_wins(self):
        # Lexical ordering of offset-bearing ISO strings is not chronological.
        # 09:00-05:00 is 14:00Z, later than 13:00+02:00 (11:00Z).
        first = self._event(
            "revision", status=CalendarStatus.REVISED,
            observed_at=datetime(2026, 12, 2, 9, 0, tzinfo=timezone(timedelta(hours=-5))),
        )
        earlier = self._event(
            "revision", status=CalendarStatus.SCHEDULED,
            observed_at=datetime(2026, 12, 2, 13, 0, tzinfo=timezone(timedelta(hours=2))),
        )
        self.assertEqual(self.store.append_batch([earlier, first]), 2)
        records = self.store.list_latest(
            start_at="2026-12-16T00:00:00Z",
            end_at="2026-12-17T00:00:00Z",
        )
        matching = [item for item in records if item.get("source_event_id") == first.source_event_id]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["status"], "REVISED")
