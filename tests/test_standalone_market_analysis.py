from __future__ import annotations

import inspect
import unittest
from datetime import datetime, timedelta

from core.unified_intelligence import UnifiedIntelligence
from data.models import Candle
from data.timeframes import get_timeframe_interval
from integration.standalone_market_analysis import StandaloneMarketAnalysisService
from security.tenant_context import TenantContext


class FakeMarketDataProvider:
    def __init__(self, candles):
        self.candles = tuple(candles)
        self.requests = []

    def fetch(self, request):
        self.requests.append(request)
        return self.candles[-request.limit:]


def candle_series(timeframe="5m", count=8, age_intervals=1):
    interval = get_timeframe_interval(timeframe)
    now = datetime.now().astimezone()
    last_open = now - interval * age_intervals
    result = []
    for index in range(count):
        timestamp = last_open - interval * (count - index - 1)
        base = 1.0 + index * 0.001
        result.append(Candle(
            timestamp=timestamp,
            open=base,
            high=base + 0.002,
            low=base - 0.001,
            close=base + 0.001,
            volume=100 + index,
        ))
    return result


class StandaloneMarketAnalysisTests(unittest.TestCase):
    def test_missing_external_filter_attestation_defaults_to_blocked(self):
        default = inspect.signature(
            StandaloneMarketAnalysisService.analyze
        ).parameters["filters_ok"].default
        self.assertIs(default, False)

    def test_live_candle_is_used_by_the_analysis_pipeline(self):
        candles = candle_series()
        provider = FakeMarketDataProvider(candles)
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="LIVE_OVERLAY_TEST",
            intelligence=UnifiedIntelligence(),
        )
        base = candles[-1]
        live = Candle(
            timestamp=base.timestamp,
            open=base.open,
            high=base.high + 0.001,
            low=base.low,
            close=base.close + 0.0005,
            volume=base.volume + 10,
        )
        result = service.analyze(
            symbol="EURUSD", timeframe="5m", limit=8, live_candle=live
        )
        self.assertEqual(result["market_data"]["last_candle_at"], live.timestamp.isoformat())
        self.assertEqual(result["market_data"]["ohlcv"][-1]["close"], live.close)
        self.assertEqual(result["market_data"]["ohlcv"][-1]["volume"], live.volume)
        self.assertFalse(result["execution_allowed"])

    def test_provider_neutral_analysis_never_authorizes_execution(self):
        provider = FakeMarketDataProvider(candle_series())
        intelligence = UnifiedIntelligence()
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="FAKE_TEST_FEED",
            intelligence=intelligence,
        )

        result = service.analyze(
            symbol="EURUSD",
            timeframe="5m",
            limit=8,
            confirmed=True,
            filters_ok=True,
        )

        candidate_invalidation = result["technical_component_evidence"]["candidate_invalidation"]
        if candidate_invalidation is not None:
            self.assertEqual(
                candidate_invalidation["status"],
                "UNVALIDATED_CANDIDATE_NOT_RISK_APPROVED",
            )
            self.assertIn("CANDLES", candidate_invalidation["method"])
        self.assertIsNone(
            result["recommendation_evidence_review"]["risk_invalidation"]
        )

        self.assertEqual(result["decision"], "ANALYSIS_ONLY")
        card = result["signal_card"]
        self.assertEqual(card["symbol"], "EURUSD")
        self.assertEqual(card["direction"], result["signal"])
        expected_visual = {
            "COMPRA": {"color": "GREEN", "arrow": "UP"},
            "VENDA": {"color": "RED", "arrow": "DOWN"},
            "AGUARDAR": {"color": "YELLOW", "arrow": "NONE"},
        }[card["direction"]]
        self.assertEqual(card["visual"]["color"], expected_visual["color"])
        self.assertEqual(card["visual"]["arrow"], expected_visual["arrow"])
        self.assertEqual(card["visual"]["score_color"], expected_visual["color"])
        self.assertEqual(card["visual"]["profit_probability_color"], "NEUTRAL")
        self.assertEqual(card["timeframe"], "5m")
        self.assertEqual(card["score_type"], "EVIDENCE_STRENGTH")
        self.assertEqual(card["trade_plan"]["status"], "BLOCKED_INCOMPLETE_VALIDATION")
        self.assertIsNone(card["trade_plan"]["entry_price"])
        self.assertIsNone(card["trade_plan"]["stop_loss"])
        self.assertIsNone(card["trade_plan"]["take_profit"])
        self.assertIsNone(card["trade_plan"]["position_size"])
        self.assertIn("PORTFOLIO_OPEN_RISK_NOT_VERIFIED", card["trade_plan"]["blockers"])
        self.assertTrue(card["trade_plan"]["candidate_invalidation_is_not_an_approved_stop"])
        self.assertFalse(card["trade_plan"]["execution_authorized"])
        self.assertFalse(card["trade_plan"]["order_submitted"])
        self.assertEqual(result["trade_plan"], card["trade_plan"])
        self.assertIsNone(card["probability_of_profit"])
        self.assertEqual(card["profit_estimate"]["status"], "NOT_AVAILABLE")
        self.assertIsNone(card["profit_estimate"]["value"])
        self.assertEqual(card["risk_estimate"]["status"], "NOT_AVAILABLE")
        self.assertIsNone(card["risk_estimate"]["value"])
        self.assertEqual(card["profit_probability"]["status"], "NOT_CALIBRATED")
        self.assertIsNone(card["profit_probability"]["value"])
        self.assertTrue(card["profit_probability"]["calibration_required"])
        self.assertTrue(card["manual_entry_only"])
        self.assertFalse(card["execution_authorized"])
        self.assertFalse(card["order_submitted"])
        self.assertFalse(result["execution_allowed"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["order_submitted"])
        self.assertEqual(result["market_data"]["source"], "FAKE_TEST_FEED")
        self.assertIn(result["signal"], {"COMPRA", "VENDA", "AGUARDAR"})

    def test_analysis_is_saved_to_decision_memory_with_stable_cycle_identity(self):
        provider = FakeMarketDataProvider(candle_series())
        saved = {}

        def save_once(record):
            if record.decision_id in saved:
                return False
            saved[record.decision_id] = record
            return True

        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="MEMORY_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            decision_sink=save_once,
        )

        first = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)
        second = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(len(saved), 1)
        record = next(iter(saved.values()))
        self.assertEqual(record.symbol, "EURUSD")
        self.assertEqual(record.timeframe, "5m")
        self.assertEqual(record.signal, first["signal"])
        self.assertEqual(record.signal, second["signal"])
        self.assertFalse(record.execution_allowed)
        self.assertEqual(first["decision_memory"]["status"], "SAVED")
        self.assertEqual(second["decision_memory"]["status"], "ALREADY_RECORDED")
        self.assertEqual(first["decision_memory"]["decision_id"], record.decision_id)


    def test_decision_memory_identity_isolated_by_provider_account_source(self):
        provider = FakeMarketDataProvider(candle_series())
        intelligence = UnifiedIntelligence()
        account_a = StandaloneMarketAnalysisService(
            provider=provider, source="broker:account-a", intelligence=intelligence
        )
        account_b = StandaloneMarketAnalysisService(
            provider=provider, source="broker:account-b", intelligence=intelligence
        )
        candle_at = "2026-11-27T12:00:00+00:00"
        id_a = account_a._decision_record_id("EURUSD", "5m", candle_at)
        id_b = account_b._decision_record_id("EURUSD", "5m", candle_at)
        self.assertNotEqual(id_a, id_b)
        self.assertEqual(
            id_a, account_a._decision_record_id("EURUSD", "5m", candle_at)
        )

    def test_decision_memory_failure_is_reported_without_faking_persistence(self):
        def fail_save(_record):
            raise OSError("storage unavailable")

        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="MEMORY_FAILURE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            decision_sink=fail_save,
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)
        self.assertEqual(result["decision_memory"]["status"], "PERSISTENCE_ERROR")
        self.assertEqual(result["decision_memory"]["error_class"], "OSError")

    def test_stale_market_data_forces_wait(self):
        provider = FakeMarketDataProvider(candle_series(age_intervals=20))
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="STALE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)
        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(result["status"], "REASSESS_REQUIRED")
        self.assertFalse(result["execution_allowed"])

    def test_ten_minute_timeframe_is_supported(self):
        self.assertEqual(get_timeframe_interval("10m"), timedelta(minutes=10))
        provider = FakeMarketDataProvider(candle_series(timeframe="10m"))
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="TEN_MINUTE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )
        result = service.analyze(symbol="EURUSD", timeframe="10m", limit=8)
        self.assertEqual(result["timeframe"], "10m")
        self.assertFalse(result["execution_authorized"])

    def test_platform_timeframe_alias_and_custom_interval_are_supported(self):
        provider = FakeMarketDataProvider(candle_series(timeframe="2m"))
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="CUSTOM_INTERVAL_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )
        result = service.analyze(symbol="EURUSD", timeframe="M2", limit=8)
        self.assertEqual(result["timeframe"], "2m")
        self.assertEqual(provider.requests[0].timeframe, "2m")
        self.assertFalse(result["execution_authorized"])

    def test_daily_weekly_fail_closed_without_provider_session_calendar(self):
        for timeframe in ("1d", "1w"):
            with self.subTest(timeframe=timeframe):
                provider = FakeMarketDataProvider(
                    candle_series(timeframe=timeframe, age_intervals=1)
                )
                evidence_calls = []
                outcome_calls = []
                service = StandaloneMarketAnalysisService(
                    provider=provider,
                    source="SESSION_CALENDAR_TEST_FEED",
                    intelligence=UnifiedIntelligence(),
                    market_data_provenance="REAL_MARKET_DATA",
                    signal_source_id="session-calendar-test",
                    signal_evidence_sink=lambda *args, **kwargs: evidence_calls.append(kwargs),
                    signal_outcome_sink=lambda *args, **kwargs: outcome_calls.append(kwargs),
                )

                result = service.analyze(
                    symbol="EURUSD",
                    timeframe=timeframe,
                    limit=8,
                    decision_context=TenantContext("tenant-a", "subject-a"),
                )

                self.assertEqual(result["signal"], "AGUARDAR")
                self.assertEqual(result["status"], "REASSESS_REQUIRED")
                self.assertEqual(
                    result["signal_cycle"]["status"],
                    "SESSION_CALENDAR_UNAVAILABLE",
                )
                self.assertIsNone(result["signal_cycle"]["valid_until"])
                self.assertFalse(result["data_integrity"]["safe_for_analysis"])
                self.assertEqual(
                    result["data_integrity"]["session_calendar_status"],
                    "SESSION_CALENDAR_UNAVAILABLE",
                )
                self.assertEqual(evidence_calls, [])
                self.assertEqual(outcome_calls, [])
                self.assertFalse(result["execution_allowed"])

    def test_unsupported_timeframe_and_unbounded_limit_are_rejected(self):
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="VALIDATION_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )
        with self.assertRaises(ValueError):
            service.analyze(symbol="EURUSD", timeframe="M0")
        with self.assertRaises(ValueError):
            service.analyze(symbol="EURUSD", timeframe="5m", limit=100000)


    def test_signal_cycle_expires_at_next_timeframe_close(self):
        interval = get_timeframe_interval("5m")
        candles = candle_series(timeframe="5m", age_intervals=2)
        # The latest closed candle's next-cycle close is already due.
        provider = FakeMarketDataProvider(candles)
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="EXPIRED_CYCLE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )

        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(result["signal_cycle"]["status"], "EXPIRED_OR_DATA_UNSAFE")
        self.assertFalse(result["execution_allowed"])

    def test_delayed_one_minute_feed_forces_wait(self):
        provider = FakeMarketDataProvider(
            candle_series(timeframe="1m", age_intervals=5)
        )
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="DELAYED_ONE_MINUTE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )

        result = service.analyze(symbol="EURUSD", timeframe="1m", limit=8)

        self.assertTrue(result["data_integrity"]["stale"])
        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(result["status"], "REASSESS_REQUIRED")
        self.assertFalse(result["execution_allowed"])



    def test_allowlisted_provider_snapshot_is_persisted_with_trusted_owner(self):
        provider = FakeMarketDataProvider(candle_series())
        calls = []
        owner = TenantContext("tenant-a", "subject-a")

        def persist(snapshot, context, snapshot_id, source_id):
            calls.append((snapshot, context, snapshot_id, source_id))
            return {"status": "RECORDED", "snapshot_id": snapshot_id}

        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="BROKER_FEED",
            intelligence=UnifiedIntelligence(),
            market_data_provenance="REAL_MARKET_DATA",
            signal_source_id="ctrader:connection-a",
            market_snapshot_sink=persist,
        )
        result = service.analyze(
            symbol="EURUSD", timeframe="5m", limit=8, decision_context=owner
        )

        self.assertEqual(len(calls), 1)
        snapshot, context, snapshot_id, source_id = calls[0]
        self.assertIs(context, owner)
        self.assertTrue(snapshot_id.startswith("market-snapshot-"))
        self.assertEqual(source_id, "ctrader:connection-a")
        self.assertEqual(snapshot.symbol, "EURUSD")
        self.assertEqual(snapshot.timeframe, "5m")
        self.assertEqual(len(snapshot.candles), 8)
        self.assertEqual(result["market_snapshot_audit"]["status"], "RECORDED")

    def test_snapshot_is_not_persisted_without_allowlisted_provider_and_owner(self):
        calls = []
        provider = FakeMarketDataProvider(candle_series())
        service = StandaloneMarketAnalysisService(
            provider=provider,
            source="UNVERIFIED_FEED",
            intelligence=UnifiedIntelligence(),
            market_snapshot_sink=lambda *args: calls.append(args),
        )
        result = service.analyze(
            symbol="EURUSD", timeframe="5m", limit=8,
            decision_context=TenantContext("tenant-a", "subject-a"),
        )
        self.assertEqual(calls, [])
        self.assertEqual(
            result["market_snapshot_audit"]["reason"],
            "TRUSTED_PROVIDER_CONTEXT_REQUIRED",
        )


    def test_snapshot_persistence_failure_is_explicit_and_does_not_fake_a_save(self):
        def fail_persist(*_args):
            raise OSError("database unavailable")

        evidence_calls = []
        outcome_calls = []
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="BROKER_FEED",
            intelligence=UnifiedIntelligence(),
            market_data_provenance="REAL_MARKET_DATA",
            signal_source_id="mt5_relay:connection-a",
            market_snapshot_sink=fail_persist,
            signal_evidence_sink=lambda *args, **kwargs: evidence_calls.append(kwargs),
            signal_outcome_sink=lambda *args, **kwargs: outcome_calls.append(kwargs),
        )
        result = service.analyze(
            symbol="EURUSD", timeframe="5m", limit=8,
            decision_context=TenantContext("tenant-a", "subject-a"),
        )
        self.assertEqual(result["market_snapshot_audit"]["status"], "PERSISTENCE_ERROR")
        self.assertEqual(result["market_snapshot_audit"]["error_class"], "OSError")
        self.assertNotIn("payload_sha256", result["market_snapshot_audit"])
        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(result["status"], "REASSESS_REQUIRED")
        self.assertIn("snapshot imutável", result["reason"])
        self.assertEqual(evidence_calls, [])
        self.assertEqual(outcome_calls, [])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["order_submitted"])

    def test_real_market_data_requires_persisted_snapshot_before_directional_signal(self):
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="BROKER_FEED",
            intelligence=UnifiedIntelligence(),
            market_data_provenance="REAL_MARKET_DATA",
            signal_source_id="mt5_relay:connection-a",
        )
        result = service.analyze(
            symbol="EURUSD", timeframe="5m", limit=8,
            decision_context=TenantContext("tenant-a", "subject-a"),
        )
        self.assertEqual(result["market_snapshot_audit"]["status"], "NOT_RECORDED")
        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(result["status"], "REASSESS_REQUIRED")
        self.assertEqual(result["signal_evidence_audit"]["status"], "NOT_CONFIGURED")
        self.assertFalse(result["execution_authorized"])

    def test_real_market_data_without_tenant_context_cannot_bypass_snapshot_lineage(self):
        calls = []
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="BROKER_FEED",
            intelligence=UnifiedIntelligence(),
            market_data_provenance="REAL_MARKET_DATA",
            market_snapshot_sink=lambda *args: calls.append(args) or {"status": "RECORDED"},
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)
        self.assertEqual(calls, [])
        self.assertEqual(result["market_snapshot_audit"]["status"], "NOT_RECORDED")
        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(result["status"], "REASSESS_REQUIRED")
        self.assertIn("snapshot imutável", result["reason"])
        self.assertFalse(result["execution_authorized"])

    def test_recommendation_evidence_review_is_advisory_and_fail_closed(self):
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="UNVERIFIED_TEST_FEED",
            intelligence=UnifiedIntelligence(),
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        technical = result["technical_component_evidence"]
        self.assertEqual(technical["strategy_version"], "technical-pipeline-v1")
        self.assertEqual(set(technical["component_scores"]), {
            "trend", "pressure", "structure", "rejection", "volume", "confirmation"
        })
        self.assertEqual(
            technical["interpretation"],
            "MODEL_COMPONENTS_ONLY_NOT_INDEPENDENT_CONFIRMATION",
        )
        self.assertIsNone(technical["probability_of_profit"])
        self.assertEqual(
            result["signal_card"]["technical_component_evidence"], technical
        )

        review = result["recommendation_evidence_review"]
        self.assertEqual(
            review["technical_signal_preserved"],
            result["technical_component_evidence"]["technical_candidate_signal"],
        )
        self.assertEqual(review["published_signal"], "AGUARDAR")
        self.assertEqual(result["signal"], "AGUARDAR")
        self.assertEqual(
            result["signal_card"]["recommendation_evidence_review"], review
        )
        self.assertEqual(
            result["technical_component_evidence"]["technical_candidate_signal"],
            result["candidate_signal"],
        )
        self.assertFalse(review["publishable_directional_recommendation"])
        self.assertEqual(review["status"], "INSUFFICIENT_OR_UNVERIFIED")
        self.assertIn("NET_COSTS_NOT_VERIFIED", review["blockers"])
        self.assertIn("NEWS_NOT_VERIFIED_OR_NOT_CHECKED", review["blockers"])
        self.assertIn("REQUIRED_EVIDENCE_MISSING", review["blockers"])
        self.assertIsNone(review["probability_of_profit"])
        self.assertFalse(review["execution_authorized"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["execution_allowed"])


    def test_cached_unverified_news_is_bound_to_analysis_and_blocks_publication(self):
        calls = []

        def read_news(symbol):
            calls.append(symbol)
            return {
                "live": True,
                "collection": {"last_state": "POLL_SUCCEEDED"},
                "classified_items": [{"affected_assets": ["USD"]}],
                "evidence_processing": {
                    "status": "CONNECTED",
                    "records": [{
                        "evidence_id": "news-evidence-1",
                        "source_id": "fed-primary",
                        "source_tier": "OFFICIAL_PRIMARY",
                        "title": "Federal Reserve policy update",
                        "url": "https://www.federalreserve.gov/example",
                        "published_at": datetime.now().astimezone().isoformat(),
                        "event_categories": ["MONETARY_POLICY"],
                        "affected_assets": ["USD"],
                        "fact_status": "UNVERIFIED_REPORT",
                        "corroboration_status": "SINGLE_SOURCE",
                        "limitations": ["headline_only", "full_article_not_verified"],
                    }],
                },
            }

        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="NEWS_CONTEXT_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            news_context_provider=read_news,
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(calls, ["EURUSD"])
        self.assertEqual(result["news_context"]["status"], "CONNECTED")
        self.assertEqual(result["news_context"]["records"][0]["fact_status"], "UNVERIFIED_REPORT")
        self.assertEqual(result["recommendation_evidence_review"]["news_status"], "UNVERIFIED")
        self.assertIn(
            "NEWS_NOT_VERIFIED_OR_NOT_CHECKED",
            result["recommendation_evidence_review"]["blockers"],
        )
        self.assertFalse(result["recommendation_evidence_review"]["publishable_directional_recommendation"])

    def test_news_context_provider_failure_is_reported_without_fabricating_clearance(self):
        def fail_news(_symbol):
            raise OSError("news cache unavailable")

        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="NEWS_CONTEXT_FAILURE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            news_context_provider=fail_news,
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(result["news_context"]["status"], "READ_ERROR")
        self.assertEqual(result["news_context"]["error_class"], "OSError")
        self.assertEqual(result["recommendation_evidence_review"]["news_status"], "NOT_CHECKED")
        self.assertIn(
            "NEWS_NOT_VERIFIED_OR_NOT_CHECKED",
            result["recommendation_evidence_review"]["blockers"],
        )


    def test_live_calendar_coverage_with_no_matching_events_is_explicitly_scoped(self):
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="CALENDAR_CONTEXT_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            calendar_context_provider=lambda symbol: {
                "status": "LIVE_CONFIGURED_SOURCES",
                "live": True,
                "coverage_complete": True,
                "coverage_scope": {
                    "instrument_currencies": ["EUR", "USD"],
                    "meaning": "configured sources only; not proof of global event absence",
                },
                "events": [],
                "worker": {"worker_running": True},
            },
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(result["recommendation_evidence_review"]["calendar_status"], "NO_RELEVANT_EVENT")
        self.assertTrue(result["calendar_context"]["coverage_complete"])
        self.assertIn(
            "not proof of global event absence",
            result["calendar_context"]["coverage_scope"]["meaning"],
        )
        self.assertNotIn(
            "CALENDAR_NOT_CHECKED",
            result["recommendation_evidence_review"]["blockers"],
        )

    def test_matching_calendar_event_requires_review_and_blocks_publication(self):
        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="CALENDAR_EVENT_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            calendar_context_provider=lambda symbol: {
                "status": "LIVE_CONFIGURED_SOURCES",
                "live": True,
                "coverage_complete": True,
                "events": [{
                    "source_id": "official-us",
                    "source_tier": "OFFICIAL_PRIMARY",
                    "currency": "USD",
                    "title": "US inflation release",
                    "impact": "HIGH",
                    "status": "SCHEDULED",
                }],
                "worker": {"worker_running": True},
            },
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(result["recommendation_evidence_review"]["calendar_status"], "UNVERIFIED")
        self.assertIn(
            "CALENDAR_EVENTS_REQUIRE_REVIEW",
            result["recommendation_evidence_review"]["blockers"],
        )
        self.assertEqual(result["calendar_context"]["events"][0]["impact"], "HIGH")

    def test_calendar_context_read_failure_does_not_claim_no_event(self):
        def fail_calendar(_symbol):
            raise OSError("calendar store unavailable")

        service = StandaloneMarketAnalysisService(
            provider=FakeMarketDataProvider(candle_series()),
            source="CALENDAR_FAILURE_TEST_FEED",
            intelligence=UnifiedIntelligence(),
            calendar_context_provider=fail_calendar,
        )
        result = service.analyze(symbol="EURUSD", timeframe="5m", limit=8)

        self.assertEqual(result["calendar_context"]["status"], "READ_ERROR")
        self.assertEqual(result["recommendation_evidence_review"]["calendar_status"], "NOT_CHECKED")
        self.assertIn(
            "CALENDAR_NOT_CHECKED",
            result["recommendation_evidence_review"]["blockers"],
        )


if __name__ == "__main__":
    unittest.main()
