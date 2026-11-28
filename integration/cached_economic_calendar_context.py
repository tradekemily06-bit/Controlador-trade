"""Read-only, cache-backed economic-calendar context for market analysis.

This adapter never fetches the network. It reads the existing calendar store
and reports whether every configured polling source is fresh. An empty result
is scoped to configured sources and a supported instrument currency mapping;
it is never represented as proof that no global event exists.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Any, Callable


_COUNTRY_CURRENCY = {
    "US": "USD",
    "GB": "GBP",
    "JP": "JPY",
    "CA": "CAD",
    "AU": "AUD",
    "NZ": "NZD",
    "CH": "CHF",
    "EU": "EUR",
    "BR": "BRL",
}


class CachedEconomicCalendarContextProvider:
    """Read configured calendar observations and worker health without network IO."""

    def __init__(
        self,
        store: Any,
        worker: Any,
        *,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        if now_provider is not None and not callable(now_provider):
            raise ValueError("now_provider must be callable")
        if store is not None and not callable(getattr(store, "list_latest", None)):
            raise TypeError("calendar store must implement list_latest")
        if worker is not None and not callable(getattr(worker, "status", None)):
            raise TypeError("calendar worker must implement status")
        self.store = store
        self.worker = worker
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _instrument_currencies(symbol: str) -> set[str]:
        if not isinstance(symbol, str):
            return set()
        normalized = symbol.strip().upper().replace("/", "").replace("-", "").replace("_", "")
        if len(normalized) == 6 and normalized.isalpha():
            return {normalized[:3], normalized[3:]}
        if len(normalized) == 3 and normalized.isalpha():
            return {normalized}
        return set()

    def __call__(self, symbol: str) -> dict[str, Any]:
        if self.store is None:
            return {
                "status": "STORE_NOT_CONFIGURED",
                "live": False,
                "coverage_complete": False,
                "events": [],
                "limitations": ["Economic calendar store is not configured."],
            }

        now = self.now_provider()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now_provider must return a timezone-aware datetime")
        now = now.astimezone(timezone.utc)
        start_at = (now - timedelta(hours=6)).isoformat()
        end_at = (now + timedelta(hours=24)).isoformat()
        currencies = self._instrument_currencies(symbol)

        all_events = self.store.list_latest(
            start_at=start_at,
            end_at=end_at,
            limit=500,
        )
        if not isinstance(all_events, list):
            raise ValueError("calendar store returned an invalid event collection")

        matched_events: list[dict[str, Any]] = []
        for event in all_events:
            if not isinstance(event, dict) or event.get("status") == "CANCELLED":
                continue
            event_currency = event.get("currency")
            if not isinstance(event_currency, str) or not event_currency:
                event_currency = _COUNTRY_CURRENCY.get(event.get("country_code"))
            if currencies and isinstance(event_currency, str) and event_currency.upper() in currencies:
                matched_events.append(event)

        worker_status = (
            self.worker.status()
            if self.worker is not None
            else {}
        )
        if not isinstance(worker_status, dict):
            worker_status = {}
        sources = worker_status.get("sources", {})
        if not isinstance(sources, dict):
            sources = {}
        raw_interval = worker_status.get("interval_seconds", 300)
        try:
            if isinstance(raw_interval, bool) or not isinstance(raw_interval, (int, float)):
                raise ValueError("invalid worker interval")
            interval = float(raw_interval)
            if not math.isfinite(interval) or not 30.0 <= interval <= 3600.0:
                raise ValueError("invalid worker interval")
            freshness_budget = min(7200.0, max(600.0, interval * 2.0))
        except (TypeError, ValueError, OverflowError):
            # Invalid worker diagnostics must never expand the freshness window.
            freshness_budget = 600.0

        source_health: list[bool] = []
        for source_state in sources.values():
            if not isinstance(source_state, dict):
                source_health.append(False)
                continue
            last_success = source_state.get("last_success_at")
            fresh = False
            if isinstance(last_success, str):
                try:
                    parsed = datetime.fromisoformat(last_success.replace("Z", "+00:00"))
                    fresh = (
                        parsed.tzinfo is not None
                        and parsed.utcoffset() is not None
                        and 0 <= (now - parsed.astimezone(timezone.utc)).total_seconds() <= freshness_budget
                    )
                except ValueError:
                    fresh = False
            source_health.append(
                source_state.get("state") in {"INGESTED", "NO_NEW_OBSERVATIONS"}
                and fresh
            )

        coverage_complete = bool(currencies) and bool(source_health) and all(source_health)
        live = worker_status.get("worker_running") is True and coverage_complete
        return {
            "status": (
                "LIVE_CONFIGURED_SOURCES" if live
                else "PARTIAL_OR_STALE" if sources
                else "WORKER_NOT_CONFIGURED"
            ),
            "live": live,
            "coverage_complete": coverage_complete,
            "coverage_scope": {
                "configured_source_ids": sorted(sources),
                "instrument_currencies": sorted(currencies),
                "window_start": start_at,
                "window_end": end_at,
                "meaning": "configured sources only; not proof of global event absence",
            },
            "events": matched_events[:100],
            "worker": worker_status,
            "limitations": [
                "only configured source adapters are covered",
                "unsupported instrument currency mappings remain unchecked",
                "calendar events require impact/risk review before directional publication",
            ],
        }
