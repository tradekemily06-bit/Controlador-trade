import pytest

from integration.postgres_economic_calendar_store import PostgresEconomicCalendarStore


class _Cursor:
    def __init__(self, row):
        self.row = row
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))

    def fetchone(self):
        return self.row

    def close(self):
        pass


def test_calendar_role_verification_accepts_only_expected_restricted_role():
    cursor = _Cursor(("controlador_calendar_ingester", "calendar_login", False, False, True, False, False))

    PostgresEconomicCalendarStore._verify_role(cursor, "controlador_calendar_ingester")

    assert cursor.calls
    assert cursor.calls[0][1] == ("controlador_calendar_ingester",)


@pytest.mark.parametrize("row", [
    ("controlador_app", "calendar_login", False, False, True, False, False),
    ("controlador_calendar_ingester", "calendar_login", True, False, True, False, False),
    ("controlador_calendar_ingester", "calendar_login", False, True, True, False, False),
    ("controlador_calendar_ingester", "unrelated_login", False, False, False, False, False),
    ("controlador_calendar_ingester", "privileged_login", False, False, True, True, False),
    ("controlador_calendar_ingester", "bypass_login", False, False, True, False, True),
    None,
])
def test_calendar_role_verification_fails_closed_for_wrong_or_privileged_role(row):
    with pytest.raises(PermissionError):
        PostgresEconomicCalendarStore._verify_role(
            _Cursor(row), "controlador_calendar_ingester"
        )


def test_calendar_store_requires_independent_read_and_ingest_factories():
    with pytest.raises(TypeError):
        PostgresEconomicCalendarStore(None, lambda: None)
    with pytest.raises(TypeError):
        PostgresEconomicCalendarStore(lambda: None, None)


def test_calendar_ingestion_service_accepts_postgres_store_protocol_without_sqlite_type_check():
    from integration.economic_calendar_ingestion import EconomicCalendarIngestionService

    class StoreProtocol:
        durable_store_name = "POSTGRES_SHARED_APPEND_ONLY"

        def initialize_schema(self):
            pass

        def append_batch(self, events):
            return len(events)

        def list_latest(self, **kwargs):
            return []

    service = EconomicCalendarIngestionService(
        store=StoreProtocol(),
        trusted_sources={
            "bls": {
                "source_tier": "OFFICIAL_PRIMARY",
                "allowed_hosts": ("bls.gov",),
            }
        },
    )

    result = service.ingest(
        source_id="bls",
        payloads=[{
            "source_event_id": "us-cpi-2026-11",
            "source_url": "https://www.bls.gov/news.release/cpi.htm",
            "title": "US Consumer Price Index",
            "country_code": "US",
            "currency": "USD",
            "scheduled_at": "2026-11-28T08:30:00-05:00",
            "observed_at": "2026-11-28T13:30:05Z",
            "impact": "HIGH",
            "status": "RELEASED",
            "actual": "2.7",
            "consensus": None,
            "previous": "2.9",
            "revised_previous": None,
        }],
    )

    assert result["inserted"] == 1
    assert result["durable_store"] == "POSTGRES_SHARED_APPEND_ONLY"
    assert result["execution_authorized"] is False
