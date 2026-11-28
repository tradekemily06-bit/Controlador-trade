from __future__ import annotations

from datetime import datetime, timedelta, timezone

from integration.cached_economic_calendar_context import CachedEconomicCalendarContextProvider


NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self, events):
        self.events = list(events)
        self.calls = []

    def list_latest(self, *, start_at, end_at, limit):
        self.calls.append((start_at, end_at, limit))
        return self.events[:limit]


class FakeWorker:
    def __init__(self, *, running=True, sources=None, interval_seconds=300):
        self.payload = {
            "worker_running": running,
            "interval_seconds": interval_seconds,
            "sources": sources or {},
        }

    def status(self):
        return self.payload


def healthy_source(source_id="fed"):
    return {
        source_id: {
            "state": "INGESTED",
            "last_success_at": (NOW - timedelta(minutes=2)).isoformat(),
        }
    }


def test_currency_pair_context_matches_only_relevant_events_and_excludes_cancelled():
    store = FakeStore([
        {"source_id": "fed", "currency": "USD", "title": "US CPI", "status": "SCHEDULED"},
        {"source_id": "ecb", "currency": None, "country_code": "EU", "title": "ECB rate", "status": "RELEASED"},
        {"source_id": "boe", "currency": "GBP", "title": "UK data", "status": "SCHEDULED"},
        {"source_id": "fed", "currency": "USD", "title": "Cancelled US data", "status": "CANCELLED"},
    ])
    worker = FakeWorker(sources=healthy_source("fed") | healthy_source("ecb"))
    provider = CachedEconomicCalendarContextProvider(
        store, worker, now_provider=lambda: NOW
    )

    result = provider("EUR/USD")

    assert result["live"] is True
    assert result["coverage_complete"] is True
    assert [event["title"] for event in result["events"]] == ["US CPI", "ECB rate"]
    assert result["coverage_scope"]["instrument_currencies"] == ["EUR", "USD"]
    assert len(store.calls) == 1


def test_unknown_instrument_mapping_never_claims_calendar_clearance():
    store = FakeStore([])
    worker = FakeWorker(sources=healthy_source())
    provider = CachedEconomicCalendarContextProvider(
        store, worker, now_provider=lambda: NOW
    )

    result = provider("SPX500")

    assert result["coverage_complete"] is False
    assert result["live"] is False
    assert result["coverage_scope"]["instrument_currencies"] == []


def test_stale_or_unavailable_source_blocks_complete_coverage():
    store = FakeStore([])
    stale = {
        "fed": {
            "state": "INGESTED",
            "last_success_at": (NOW - timedelta(hours=2)).isoformat(),
        },
        "ecb": {
            "state": "SOURCE_UNAVAILABLE",
            "last_success_at": (NOW - timedelta(minutes=2)).isoformat(),
        },
    }
    provider = CachedEconomicCalendarContextProvider(
        store, FakeWorker(sources=stale), now_provider=lambda: NOW
    )

    result = provider("EURUSD")

    assert result["coverage_complete"] is False
    assert result["live"] is False
    assert result["status"] == "PARTIAL_OR_STALE"


def test_missing_store_and_timezone_naive_clock_are_explicit():
    missing = CachedEconomicCalendarContextProvider(None, None, now_provider=lambda: NOW)
    assert missing("EURUSD")["status"] == "STORE_NOT_CONFIGURED"

    store = FakeStore([])
    provider = CachedEconomicCalendarContextProvider(
        store, FakeWorker(sources=healthy_source()),
        now_provider=lambda: datetime(2026, 11, 28, 20, 0),
    )
    try:
        provider("EURUSD")
    except ValueError as exc:
        assert "timezone-aware" in str(exc)
    else:
        raise AssertionError("naive clock must be rejected")



def test_invalid_worker_intervals_never_expand_calendar_freshness_budget():
    for interval in (True, float("nan"), float("inf"), -1, 10**100, "3600"):
        store = FakeStore([])
        source = healthy_source()
        source["fed"]["last_success_at"] = (NOW - timedelta(minutes=11)).isoformat()
        worker = FakeWorker(sources=source, interval_seconds=interval)
        provider = CachedEconomicCalendarContextProvider(
            store, worker, now_provider=lambda: NOW
        )

        result = provider("EURUSD")

        assert result["coverage_complete"] is False
        assert result["live"] is False
