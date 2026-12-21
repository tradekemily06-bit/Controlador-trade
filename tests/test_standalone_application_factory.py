from __future__ import annotations

import unittest
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from analysis.decision_record import DecisionRecord
from analysis.tenant_market_snapshot_store import TenantMarketSnapshotStore
from analysis.tenant_strategy_trial_ledger import TenantStrategyTrialLedger
from core.p122_broker_market_data import BrokerMarketDataSnapshot
from data.models import Candle
from security.tenant_context import TenantContext
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_scoped_learning_state import TenantScopedLearningStateStore
from security.tenant_scoped_decision_memory import TenantScopedDecisionMemory
from core.unified_intelligence import ApplicationArea
from integration.standalone_application_factory import build_standalone_application
from integration.ecosystem_service import EcosystemService


class FakeService:
    senior_context = None

    def system_status(self):
        return {"state": "READY"}

    def risk_status(self):
        return {"allowed": False}

    def operational_observability(self):
        return {"execution": {"allowed": False}}

    def notification_summary(self):
        return {"items": []}

    def learning_summary(self):
        return {"execution_allowed": False}

    def learning_sources_view(self):
        return [{"source_id": "source-1"}]

    def learning_resources_view(self):
        return [{"resource_id": "resource-1"}]

    def learning_observations_view(self):
        return [{"resource_id": "resource-1"}]

    def learning_activities_view(self):
        return [{"activity_id": "activity-1"}]

    def news_status(self, limit=10):
        return {"provider": "UNCONFIGURED", "live": False, "items": []}

    def statistics(self):
        return {"total": 0}

    def decision_report(self, limit=1000):
        return {
            "report_type": "STANDALONE_DECISION_REPORT",
            "record_count": 0,
            "records": [],
            "export_json": "{}",
            "execution_authorized": False,
        }


    def replay(self, cases):
        return [{"step": index, "symbol": case.get("symbol")} for index, case in enumerate(cases, start=1)]

    def memory_view(self, limit=50):
        return []

    def connections(self):
        return {"broker": "NOT_CONNECTED"}

    def saas_status(self):
        return {"identity": "NOT_CONFIGURED"}


class StandaloneApplicationFactoryTests(unittest.TestCase):
    def test_existing_read_only_services_are_wired_to_shared_intelligence(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        architecture = app.architecture()
        self.assertEqual(architecture["architecture"], "ONE_SHARED_INTELLIGENCE")
        self.assertEqual(architecture["area_handler_registration_status"]["command_cabin"], "REGISTERED")
        self.assertEqual(architecture["area_handler_registration_status"]["analysis"], "REGISTERED")
        self.assertEqual(architecture["area_handler_registration_status"]["study"], "REGISTERED")
        self.assertEqual(architecture["area_handler_registration_status"]["memory"], "REGISTERED")
        self.assertEqual(architecture["area_handler_registration_status"]["control_center"], "REGISTERED")
        self.assertEqual(architecture["area_handler_registration_status"]["tax_reserve"], "REGISTERED")
        self.assertEqual(architecture["area_handler_registration_status"]["ecosystem_assistant"], "REGISTERED")
        self.assertEqual(len(architecture["area_handler_registration_status"]), 7)
        self.assertTrue(architecture["all_area_handlers_registered"])

    def test_fiscal_and_assistant_areas_remain_routable_when_unconfigured(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        fiscal = app.handle(area=ApplicationArea.TAX_RESERVE, task="consultar")
        assistant = app.handle(area=ApplicationArea.ECOSYSTEM_ASSISTANT, task="consultar")
        self.assertEqual(fiscal["status"], "HANDLER_REGISTERED")
        self.assertEqual(fiscal["result"]["status"], "NOT_CONFIGURED")
        self.assertEqual(assistant["status"], "HANDLER_REGISTERED")
        self.assertEqual(assistant["result"]["status"], "NOT_CONFIGURED")
        self.assertEqual(fiscal["service_status"], "NOT_CONFIGURED")
        self.assertEqual(assistant["service_status"], "NOT_CONFIGURED")
        self.assertEqual(fiscal["functional_readiness"], "NOT_ATTESTED")
        self.assertEqual(assistant["functional_readiness"], "NOT_ATTESTED")
        self.assertFalse(fiscal["execution_authorized"])
        self.assertFalse(assistant["execution_authorized"])

    def test_command_cabin_is_read_only(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(area=ApplicationArea.COMMAND_CABIN, task="status")
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["result"]["execution_authorized"])

    def test_analysis_requires_validated_market_context(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(area=ApplicationArea.ANALYSIS, task="analisar")
        self.assertEqual(result["result"]["status"], "DATA_PROVIDER_NOT_CONFIGURED")
        self.assertFalse(result["execution_authorized"])

    def test_missing_fiscal_owner_rejected(self):
        from finance.fiscal_reserve import FiscalReserve
        with self.assertRaises(ValueError):
            build_standalone_application(
                ecosystem_service=FakeService(),
                fiscal_reserve=FiscalReserve(),
            )


    def test_study_area_exposes_existing_learning_subsystems(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        for operation, expected in (
            ("sources", "learning_sources"),
            ("resources", "resources"),
            ("observations", "observations"),
            ("activities", "activities"),
        ):
            result = app.handle(
                area=ApplicationArea.STUDY,
                task="consultar",
                context={"operation": operation},
            )
            self.assertEqual(result["status"], "HANDLER_REGISTERED")
            self.assertIn(expected, result["result"])


    def test_assistant_receives_shared_intelligence_context(self):
        class FakeAssistant:
            def __init__(self):
                self.received = None

            def ask(self, **kwargs):
                self.received = kwargs.get("shared_intelligence_context")
                return {"answer": "Consulta somente leitura"}

        assistant = FakeAssistant()
        app = build_standalone_application(
            ecosystem_service=FakeService(),
            assistant=assistant,
            trusted_identity="trusted-user",
            fiscal_owner_id="trusted-owner",
        )
        result = app.handle(
            area=ApplicationArea.ECOSYSTEM_ASSISTANT,
            task="Explique o estado do ecossistema",
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(assistant.received["architecture"], "ONE_SHARED_INTELLIGENCE")
        self.assertEqual(assistant.received["area"], "ecosystem_assistant")
        self.assertIn("risk_assessment", assistant.received["shared_capabilities"])
        self.assertFalse(result["execution_authorized"])

    def test_remote_assistant_uses_verified_tenant_without_local_fiscal_identity(self):
        owner = TenantContext("tenant-remote", "subject-remote")

        class FakeAssistant:
            def __init__(self):
                self.received = None

            def ask_tenant(self, tenant_context, fiscal_store_factory, message, cid=None):
                self.received = (tenant_context, fiscal_store_factory, message, cid)
                return {
                    "answer": "Consulta isolada",
                    "scope": "TENANT_AND_SUBJECT",
                    "execution_allowed": False,
                }

        class FakeFiscalFactory:
            pass

        assistant = FakeAssistant()
        fiscal_factory = FakeFiscalFactory()
        app = build_standalone_application(
            ecosystem_service=FakeService(),
            assistant=assistant,
            tenant_fiscal_store_factory=fiscal_factory,
            remote_access_required=True,
        )

        result = app.handle(
            area=ApplicationArea.ECOSYSTEM_ASSISTANT,
            task="Consultar somente meus dados",
            context={
                "verified_tenant_context": owner,
                "conversation_id": "conversation-123",
            },
        )

        assert assistant.received == (
            owner, fiscal_factory, "Consultar somente meus dados", "conversation-123"
        )
        assert result["result"]["scope"] == "TENANT_AND_SUBJECT"
        assert result["execution_authorized"] is False


    def test_study_area_exposes_existing_learning_attempts(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="consultar tentativas",
            context={"operation": "attempts"},
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(result["result"]["attempts"], [])
        self.assertFalse(result["execution_authorized"])

    def test_study_area_exposes_existing_laboratory_replay(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="replay de laboratório",
            context={"operation": "replay", "cases": [{"symbol": "EURUSD"}]},
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(result["result"]["replay"][0]["symbol"], "EURUSD")
        self.assertFalse(result["execution_authorized"])

    def test_study_replay_rejects_empty_or_oversized_case_lists(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        with self.assertRaises(ValueError):
            app.handle(
                area=ApplicationArea.STUDY,
                task="replay",
                context={"operation": "replay", "cases": []},
            )

    def test_analysis_exposes_decision_report(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        report = app.handle(
            area=ApplicationArea.ANALYSIS,
            task="exportar relatório",
            context={"operation": "reports"},
        )
        self.assertEqual(report["result"]["reporting_status"], "DECISION_REPORT_READY")
        self.assertEqual(report["result"]["report"]["report_type"], "STANDALONE_DECISION_REPORT")
        self.assertFalse(report["execution_authorized"])

    def test_analysis_area_exposes_existing_statistics_and_news(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        stats = app.handle(
            area=ApplicationArea.ANALYSIS,
            task="consultar",
            context={"operation": "statistics"},
        )
        news = app.handle(
            area=ApplicationArea.ANALYSIS,
            task="consultar",
            context={"operation": "news"},
        )
        self.assertEqual(stats["result"]["reporting_status"], "STATISTICS_AVAILABLE")
        self.assertEqual(news["result"]["news"]["live"], False)

    def test_analysis_exposes_calendar_store_without_claiming_live_refresh(self):
        class FakeCalendarStore:
            def __init__(self):
                self.received = None

            def list_latest(self, **kwargs):
                self.received = kwargs
                return [{"source_id": "bls", "title": "US CPI", "actual": None}]

        store = FakeCalendarStore()
        app = build_standalone_application(
            ecosystem_service=FakeService(),
            economic_calendar_store=store,
        )
        result = app.handle(
            area=ApplicationArea.ANALYSIS,
            task="consultar calendário",
            context={
                "operation": "economic_calendar",
                "start_at": "2026-11-28T00:00:00Z",
                "end_at": "2026-11-29T00:00:00Z",
                "limit": 100,
            },
        )

        assert result["result"]["status"] == "STORED_OBSERVATIONS"
        assert result["result"]["events"][0]["actual"] is None
        assert result["result"]["live"] is False
        assert result["result"]["source_refresh"] == "NOT_REPORTED"
        assert store.received["limit"] == 100
        assert result["execution_authorized"] is False

    def test_analysis_reports_calendar_not_configured_without_store(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(
            area=ApplicationArea.ANALYSIS,
            task="consultar calendário",
            context={"operation": "economic_calendar"},
        )
        assert result["result"]["status"] == "CALENDAR_STORE_NOT_CONFIGURED"
        assert result["result"]["live"] is False

    def test_analysis_calendar_rejects_invalid_query_window_and_limit(self):
        class FakeCalendarStore:
            def list_latest(self, **kwargs):
                return []

        app = build_standalone_application(
            ecosystem_service=FakeService(),
            economic_calendar_store=FakeCalendarStore(),
        )
        with self.assertRaises(ValueError):
            app.handle(
                area=ApplicationArea.ANALYSIS,
                task="consultar calendário",
                context={"operation": "calendar", "start_at": "today", "end_at": "tomorrow"},
            )
        with self.assertRaises(ValueError):
            app.handle(
                area=ApplicationArea.ANALYSIS,
                task="consultar calendário",
                context={
                    "operation": "calendar",
                    "start_at": "2026-11-28T00:00:00Z",
                    "end_at": "2026-11-29T00:00:00Z",
                    "limit": True,
                },
            )



    def test_study_registered_replay_uses_only_persisted_tenant_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "tenant-signal-evidence.sqlite3"
            owner = TenantContext("tenant-a", "subject-a")
            snapshot_store = TenantMarketSnapshotStore(database)
            ledger = TenantStrategyTrialLedger(database)
            start = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
            candles = []
            for index in range(40):
                base = 1.1 + index * 0.0001
                candles.append(Candle(
                    timestamp=start + timedelta(minutes=5 * index),
                    open=base,
                    high=base + 0.0005,
                    low=base - 0.0003,
                    close=base + 0.0002,
                    volume=100 + index,
                ))
            market_snapshot = BrokerMarketDataSnapshot(
                symbol="EURUSD", timeframe="5m", candles=tuple(candles),
                source="test-provider",
                received_at=start + timedelta(minutes=5 * 40),
            )
            snapshot_store.record(
                owner, snapshot_id="persisted-snapshot-1",
                source_id="ctrader:connection-a", snapshot=market_snapshot,
            )
            app = build_standalone_application(
                ecosystem_service=FakeService(),
                strategy_trial_ledger=ledger,
                strategy_trial_context=owner,
                market_snapshot_store=snapshot_store,
            )

            result = app.handle(
                area=ApplicationArea.STUDY,
                task="reproduzir snapshot",
                context={
                    "operation": "evaluate_registered_snapshot_trial",
                    "snapshot_id": "persisted-snapshot-1",
                    "phase": "SELECTION",
                    "experiment_id": "snapshot-replay-test",
                    "trial_id": "trial-1",
                    "strategy_version": "technical-pipeline-v1",
                    "take_profit_distance": 0.002,
                    "stop_loss_distance": 0.002,
                },
            )

            self.assertEqual(result["status"], "HANDLER_REGISTERED")
            replay = result["result"]
            self.assertEqual(
                replay["data_provenance"]["persisted_market_snapshot"]["snapshot_id"],
                "persisted-snapshot-1",
            )
            self.assertEqual(
                replay["data_provenance"]["persisted_market_snapshot"]["source_id"],
                "ctrader:connection-a",
            )
            self.assertFalse(replay["execution_authorized"])
            self.assertFalse(replay["orders_submitted"])
            self.assertFalse(replay["promotion_allowed"])

    def test_study_exposes_research_position_sizing_without_execution(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="calcular tamanho de pesquisa",
            context={
                "operation": "calculate_research_position_size",
                "instrument_specification": {
                    "symbol": "EURUSD",
                    "tick_size": 0.0001,
                    "tick_value_per_lot_account_currency": 10.0,
                    "minimum_quantity": 0.01,
                    "maximum_quantity": 100.0,
                    "quantity_step": 0.01,
                    "margin_required_per_lot_account_currency": 1000.0,
                    "account_currency": "USD",
                    "source_id": "caller-broker-spec",
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                },
                "account_equity": 10000.0,
                "risk_percent": 1.0,
                "entry_price": 1.1,
                "stop_price": 1.095,
                "available_margin": 10000.0,
                "existing_open_risk_account_currency": 0.0,
                "round_trip_cost_per_lot_account_currency": 2.0,
                "cost_source_id": "caller-broker-costs",
                "cost_observed_at": datetime.now(timezone.utc).isoformat(),
                "adverse_slippage_ticks": 2.0,
                "gap_buffer_ticks": 3.0,
            },
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(result["result"]["status"], "RESEARCH_SIZE_AVAILABLE")
        self.assertEqual(result["result"]["quantity"], 0.18)
        self.assertFalse(result["result"]["execution_authorized"])
        self.assertFalse(result["result"]["order_submitted"])

    def test_study_position_sizing_rejects_missing_cost_inputs(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="calcular tamanho sem custos",
            context={
                "operation": "calculate_research_position_size",
                "instrument_specification": {},
            },
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(result["result"]["status"], "INSUFFICIENT_OR_INVALID_RISK_INPUTS")
        self.assertFalse(result["execution_authorized"])

    def test_study_exposes_fail_closed_cost_adjusted_robustness(self):
        owner = TenantContext("tenant-a", "subject-a")
        app = build_standalone_application(
            ecosystem_service=FakeService(),
            strategy_trial_context=owner,
        )
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="avaliar robustez líquida",
            context={
                "operation": "evaluate_cost_adjusted_robustness",
                "selection_periods": [],
                "out_of_sample_periods": [],
                "benchmark_net_returns": [],
                "benchmark_costs_included": False,
                "selection_trial_sharpes_net": [],
                "selected_trial_index": 0,
                "effective_num_trials": 1,
                "num_trials": 1,
                "trade_count": 0,
                "periods_per_year": 252,
            },
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(
            result["result"]["cost_status"],
            "BENCHMARK_COSTS_NOT_ATTESTED_NET",
        )
        self.assertFalse(result["result"]["promotion_allowed"])
        self.assertFalse(result["execution_authorized"])


    def test_study_exposes_descriptive_forecast_calibration_without_promotion(self):
        app = build_standalone_application(ecosystem_service=FakeService())
        forecasts = [{
            "forecast_id": f"forecast-{index}",
            "probability": 0.8,
            "outcome": 1 if index % 5 else 0,
            "forecast_created_at": "2026-11-28T10:00:00Z",
            "outcome_observed_at": "2026-11-28T10:05:00Z",
            "outcome_source_id": "caller-reconciled-source",
            "outcome_verified_at": "2026-11-28T10:06:00Z",
            "cost_status": "ALL_COSTS_RECONCILED",
        } for index in range(60)]
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="avaliar calibração histórica",
            context={
                "operation": "evaluate_forecast_calibration",
                "forecasts": forecasts,
                "outcome_basis": "NET_PROFIT_AFTER_ALL_COSTS",
            },
        )
        self.assertEqual(result["status"], "HANDLER_REGISTERED")
        self.assertEqual(result["result"]["status"], "DESCRIPTIVE_SAMPLE_AVAILABLE")
        self.assertFalse(result["result"]["calibrated_probability_model_established"])
        self.assertFalse(result["result"]["promotion_allowed"])
        self.assertFalse(result["execution_authorized"])


if __name__ == "__main__":
    unittest.main()


    def test_study_persists_and_lists_cost_adjusted_robustness_assessments(self):
        owner = TenantContext("tenant-a", "subject-a")
        with tempfile.TemporaryDirectory() as temp:
            ledger = TenantStrategyTrialLedger(Path(temp) / "tenant-signal-evidence.sqlite3")
            app = build_standalone_application(
                ecosystem_service=FakeService(),
                strategy_trial_context=owner,
                strategy_trial_ledger=ledger,
            )
            context = {
                "operation": "evaluate_cost_adjusted_robustness",
                "experiment_id": "robustness-exp-1",
                "assessment_id": "robustness-assessment-1",
                "selection_periods": [],
                "out_of_sample_periods": [],
                "benchmark_net_returns": [],
                "benchmark_costs_included": False,
                "selection_trial_sharpes_net": [],
                "selected_trial_index": 0,
                "effective_num_trials": 1,
                "num_trials": 1,
                "trade_count": 0,
                "periods_per_year": 252,
            }
            evaluated = app.handle(
                area=ApplicationArea.STUDY,
                task="persistir avaliação de robustez",
                context=context,
            )
            self.assertEqual(evaluated["status"], "HANDLER_REGISTERED")
            self.assertEqual(evaluated["result"]["persistence_status"], "RECORDED")
            self.assertFalse(evaluated["result"]["execution_authorized"])
            self.assertFalse(evaluated["result"]["promotion_allowed"])

            history = app.handle(
                area=ApplicationArea.STUDY,
                task="consultar avaliações de robustez",
                context={
                    "operation": "cost_adjusted_robustness_history",
                    "experiment_id": "robustness-exp-1",
                    "limit": 10,
                },
            )
            self.assertEqual(history["result"]["status"], "RECORDED_ASSESSMENTS")
            self.assertEqual(len(history["result"]["assessments"]), 1)
            self.assertEqual(
                history["result"]["assessments"][0]["assessment_id"],
                "robustness-assessment-1",
            )
            self.assertFalse(history["execution_authorized"])



def test_ecosystem_service_replay_for_tenant_uses_only_the_supplied_tenant():
    service = EcosystemService()
    owner = TenantContext("tenant-remote", "subject-remote")
    received = []

    class Record:
        def __init__(self, symbol):
            self.symbol = symbol

        def to_dict(self):
            return {"symbol": self.symbol, "execution_allowed": False}

    def analyze_for_tenant(payload, context):
        received.append((payload, context))
        return Record(payload["symbol"])

    service.analyze_for_tenant = analyze_for_tenant
    result = service.replay_for_tenant(
        [{"symbol": "EURUSD"}, {"symbol": "GBPUSD"}], owner
    )

    assert [item["symbol"] for item in result] == ["EURUSD", "GBPUSD"]
    assert [context for _, context in received] == [owner, owner]


def test_ecosystem_service_replay_for_tenant_rejects_local_context():
    service = EcosystemService()
    with unittest.TestCase().assertRaises(PermissionError):
        service.replay_for_tenant([], TenantContext("local-single-user", "local"))


def test_remote_study_replay_uses_verified_request_tenant_not_global_replay():
    local_owner = TenantContext("local-single-user", "configured-user")
    request_owner = TenantContext("tenant-remote", "subject-remote")

    class ReplayService(FakeService):
        def replay(self, cases):
            raise AssertionError("global replay must never be used for a remote tenant")

        def replay_for_tenant(self, cases, context):
            self.received = (cases, context)
            return [{"step": 1, "symbol": cases[0]["symbol"]}]

    service = ReplayService()
    app = build_standalone_application(
        ecosystem_service=service,
        strategy_trial_context=local_owner,
        remote_access_required=True,
    )
    result = app.handle(
        area=ApplicationArea.STUDY,
        task="replay remoto",
        context={
            "operation": "replay",
            "cases": [{"symbol": "EURUSD"}],
            "verified_tenant_context": request_owner,
        },
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert service.received == ([{"symbol": "EURUSD"}], request_owner)
    assert result["result"]["replay"][0]["symbol"] == "EURUSD"
    assert result["execution_authorized"] is False
    assert result["result"]["promotion_allowed"] is False


def test_remote_study_replay_fails_closed_when_tenant_replay_is_missing():
    local_owner = TenantContext("local-single-user", "configured-user")
    request_owner = TenantContext("tenant-remote", "subject-remote")

    class LegacyOnlyService(FakeService):
        def replay(self, cases):
            raise AssertionError("global replay must not be used as a fallback")

    app = build_standalone_application(
        ecosystem_service=LegacyOnlyService(),
        strategy_trial_context=local_owner,
        remote_access_required=True,
    )
    result = app.handle(
        area=ApplicationArea.STUDY,
        task="replay remoto sem adaptador",
        context={
            "operation": "laboratory_replay",
            "cases": [{"symbol": "EURUSD"}],
            "verified_tenant_context": request_owner,
        },
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert result["result"]["status"] == "TENANT_SCOPED_REPLAY_NOT_CONNECTED"
    assert result["execution_authorized"] is False
    assert result["result"]["promotion_allowed"] is False


def test_study_handler_prefers_verified_request_tenant_over_local_context():
    local_owner = TenantContext("local-single-user", "configured-user")
    request_owner = TenantContext("tenant-remote", "subject-remote")

    class Ledger:
        storage = None

        def __init__(self):
            self.received = None

        def list_experiment(self, context, experiment_id):
            self.received = (context, experiment_id)
            return [{"trial_id": "trial-remote"}]

    ledger = Ledger()
    app = build_standalone_application(
        ecosystem_service=FakeService(),
        strategy_trial_ledger=ledger,
        strategy_trial_context=local_owner,
    )
    result = app.handle(
        area=ApplicationArea.STUDY,
        task="consultar ensaios",
        context={
            "operation": "strategy_trials",
            "experiment_id": "exp-remote",
            "verified_tenant_context": request_owner,
        },
    )
    assert result["status"] == "HANDLER_REGISTERED"
    assert ledger.received == (request_owner, "exp-remote")
    assert result["result"]["strategy_trials"] == [{"trial_id": "trial-remote"}]
    assert result["execution_authorized"] is False



def test_seven_visible_areas_share_one_read_only_simulation_facade():
    class FakeAssistant:
        def ask(self, **kwargs):
            return {"answer": "somente leitura", "execution_authorized": False}

    class FakeReserve:
        def summary(self, owner_id):
            return {"owner": owner_id, "execution_authorized": False}

    class FakePending:
        def summary(self, owner_id):
            return {"owner": owner_id, "total": 0, "execution_authorized": False}

    reserve = FakeReserve()
    foreign = FakePending()
    domestic = FakePending()
    app = build_standalone_application(
        ecosystem_service=FakeService(),
        fiscal_reserve=reserve,
        fiscal_owner_id="simulation-owner",
        foreign_pending=foreign,
        domestic_pending=domestic,
        assistant=FakeAssistant(),
        trusted_identity="simulation-subject",
    )

    architecture = app.architecture()
    visible = {
        "command_cabin", "analysis", "study", "memory",
        "tax_reserve", "ecosystem_assistant", "control_center",
    }
    assert set(architecture["area_handler_registration_status"]) == visible
    assert all(value == "REGISTERED" for value in architecture["area_handler_registration_status"].values())
    assert architecture["all_area_handlers_registered"] is True
    assert set(architecture["area_functional_readiness"]) == visible
    assert all(value == "NOT_ATTESTED" for value in architecture["area_functional_readiness"].values())
    assert "decision_memory" in architecture["internal_capabilities"]

    requests = (
        (ApplicationArea.COMMAND_CABIN, "status", {}),
        (ApplicationArea.ANALYSIS, "statistics", {"operation": "statistics"}),
        (ApplicationArea.STUDY, "position sizing", {
            "operation": "calculate_research_position_size",
            "instrument_specification": {
                "symbol": "EURUSD", "tick_size": 0.0001,
                "tick_value_per_lot_account_currency": 10.0,
                "minimum_quantity": 0.01, "maximum_quantity": 100.0,
                "quantity_step": 0.01,
                "margin_required_per_lot_account_currency": 1000.0,
                "account_currency": "USD", "source_id": "sim-spec",
                "observed_at": "2026-11-28T12:00:00Z",
            },
            "account_equity": 10000.0, "risk_percent": 1.0,
            "entry_price": 1.1, "stop_price": 1.095,
            "available_margin": 10000.0,
            "round_trip_cost_per_lot_account_currency": 2.0,
            "cost_source_id": "sim-cost", "cost_observed_at": "2026-11-28T12:00:00Z",
        }),
        (ApplicationArea.MEMORY, "consultar histórico", {"operation": "history"}),
        (ApplicationArea.TAX_RESERVE, "summary", {}),
        (ApplicationArea.ECOSYSTEM_ASSISTANT, "resumir estado", {}),
        (ApplicationArea.CONTROL_CENTER, "status", {}),
    )
    results = [
        app.handle(area=area, task=task, context=context)
        for area, task, context in requests
    ]
    assert all(item["status"] == "HANDLER_REGISTERED" for item in results)
    assert all(item["execution_authorized"] is False for item in results)
    assert all(
        item.get("result", {}).get("execution_authorized", False) is False
        for item in results
    )


def test_fiscal_handler_prefers_verified_request_tenant_over_local_context():
    from types import SimpleNamespace

    local_owner = TenantContext("local-single-user", "configured-user")
    request_owner = TenantContext("tenant-remote", "subject-remote")

    class FiscalFactory:
        def __init__(self):
            self.received = None
            self.repositories = SimpleNamespace(
                owner_id="tenant:opaque-owner",
                reserve=SimpleNamespace(summary=lambda owner_id: {"owner": owner_id}),
                foreign_pending=SimpleNamespace(summary=lambda owner_id: {"owner": owner_id}),
                domestic_pending=SimpleNamespace(summary=lambda owner_id: {"owner": owner_id}),
            )

        def get(self, context):
            self.received = context
            return self.repositories

    factory = FiscalFactory()
    app = build_standalone_application(
        ecosystem_service=FakeService(),
        trusted_identity="configured-user",
        trusted_tenant_context=local_owner,
        strategy_trial_context=local_owner,
        tenant_fiscal_store_factory=factory,
    )
    result = app.handle(
        area=ApplicationArea.TAX_RESERVE,
        task="consultar reserva fiscal",
        context={
            "verified_tenant_context": request_owner,
            "tenant_context": TenantContext("tenant-spoofed", "mallory"),
        },
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert factory.received == request_owner
    assert result["result"]["scope"] == "TENANT_AND_SUBJECT"
    assert result["result"]["reserve"]["owner"] == "tenant:opaque-owner"
    assert result["execution_authorized"] is False


def test_fiscal_handler_does_not_trust_plain_request_tenant_context():
    from types import SimpleNamespace

    local_owner = TenantContext("local-single-user", "configured-user")
    spoofed_owner = TenantContext("tenant-spoofed", "mallory")

    class FiscalFactory:
        def get(self, context):
            raise AssertionError("unverified request context must not select a tenant repository")

    app = build_standalone_application(
        ecosystem_service=FakeService(),
        trusted_identity="configured-user",
        trusted_tenant_context=local_owner,
        strategy_trial_context=local_owner,
        fiscal_reserve=SimpleNamespace(summary=lambda owner_id: {"owner": owner_id}),
        fiscal_owner_id="legacy-local-owner",
        tenant_fiscal_store_factory=FiscalFactory(),
    )
    result = app.handle(
        area=ApplicationArea.TAX_RESERVE,
        task="consultar reserva fiscal",
        context={"tenant_context": spoofed_owner},
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert result["result"]["scope"] == "LOCAL_SINGLE_USER"
    assert result["result"]["reserve"]["owner"] == "legacy-local-owner"
    assert result["execution_authorized"] is False


def test_remote_study_snapshot_write_uses_verified_tenant_storage_end_to_end():
    with tempfile.TemporaryDirectory() as directory:
        store = TenantScopedLearningStateStore(
            SQLiteTenantStorage(Path(directory) / "tenant-state.sqlite3")
        )
        owner = TenantContext("tenant-remote", "subject-remote")
        other_subject = TenantContext("tenant-remote", "subject-other")
        app = build_standalone_application(
            ecosystem_service=FakeService(),
            tenant_learning_state_store=store,
            remote_access_required=True,
        )
        snapshot = {
            "sources": {
                "source-1": {
                    "source_id": "source-1", "source_type": "LINK",
                    "uri": "https://example.com/study", "status": "QUARANTINED",
                    "content_verified": False, "security_checked": False,
                    "knowledge_validated": False,
                }
            },
            "resources": {
                "resource-1": {
                    "resource_id": "resource-1", "title": "Market structure",
                    "content_type": "ARTICLE", "status": "ANALYZED",
                    "tags": ["market-structure"],
                }
            },
            "observations": [{
                "resource_id": "resource-1", "statement": "Higher highs and higher lows",
                "concepts": ["trend"], "evidence": "Study note", "confidence": 0.8,
                "validated": False, "event_id": "observation-event-1",
            }],
            "activities": {
                "activity-1": {
                    "activity_id": "activity-1", "prompt": "Identify the trend",
                    "expected_concepts": ["trend"], "difficulty": "BASIC",
                }
            },
            "attempts": [{
                "activity_id": "activity-1", "answer": "Uptrend",
                "correct": None, "feedback": "Pending review",
                "event_id": "attempt-event-1",
            }],
        }
        result = app.handle(
            area=ApplicationArea.STUDY,
            task="salvar snapshot de estudo",
            context={
                "operation": "save_learning_snapshot",
                **snapshot,
                "verified_tenant_context": owner,
            },
        )
        assert result["status"] == "HANDLER_REGISTERED"
        assert result["result"]["status"] == "TENANT_STUDY_SNAPSHOT_SAVED"
        assert result["result"]["scope"] == "TENANT_AND_SUBJECT"
        assert result["result"]["counts"] == {
            "sources": 1, "resources": 1, "observations": 1,
            "activities": 1, "attempts": 1,
        }
        assert result["execution_authorized"] is False
        assert result["result"]["learning_authorizes_trading"] is False

        loaded = store.load(owner)
        assert list(loaded["sources"]) == ["source-1"]
        assert list(loaded["resources"]) == ["resource-1"]
        assert loaded["observations"][0].event_id == "observation-event-1"
        assert list(loaded["activities"]) == ["activity-1"]
        assert loaded["attempts"][0].event_id == "attempt-event-1"
        assert store.load(other_subject) == {
            "sources": {}, "resources": {}, "observations": [],
            "activities": {}, "attempts": [],
        }


def test_remote_study_snapshot_rejects_caller_forged_validation_claims():
    owner = TenantContext("tenant-remote", "subject-remote")
    with tempfile.TemporaryDirectory() as directory:
        store = TenantScopedLearningStateStore(
            SQLiteTenantStorage(str(Path(directory) / "tenant-state.sqlite3"))
        )
        app = build_standalone_application(
            ecosystem_service=FakeService(),
            tenant_learning_state_store=store,
            remote_access_required=True,
        )
        forged_source = app.handle(
            area=ApplicationArea.STUDY,
            task="forge validated source",
            context={
                "operation": "save_learning_snapshot",
                "sources": {"source-1": {
                    "source_id": "source-1", "source_type": "LINK",
                    "uri": "https://example.com", "status": "VALIDATED",
                    "content_verified": True, "security_checked": True,
                    "knowledge_validated": True,
                }},
                "resources": {}, "observations": [], "activities": {}, "attempts": [],
                "verified_tenant_context": owner,
            },
        )
        assert forged_source["result"]["status"] == "TRUSTED_STUDY_ASSERTIONS_REJECTED"
        assert store.load(owner)["sources"] == {}

        forged_observation = app.handle(
            area=ApplicationArea.STUDY,
            task="forge validated observation",
            context={
                "operation": "save_learning_snapshot",
                "sources": {}, "resources": {}, "observations": [{
                    "resource_id": "resource-1", "statement": "claim",
                    "validated": True, "event_id": "event-1",
                }],
                "activities": {}, "attempts": [],
                "verified_tenant_context": owner,
            },
        )
        assert forged_observation["result"]["status"] == "TRUSTED_STUDY_ASSERTIONS_REJECTED"
        assert store.load(owner)["observations"] == []


def test_remote_study_snapshot_write_fails_closed_without_tenant_store():
    owner = TenantContext("tenant-remote", "subject-remote")
    app = build_standalone_application(
        ecosystem_service=FakeService(),
        remote_access_required=True,
    )
    result = app.handle(
        area=ApplicationArea.STUDY,
        task="salvar sem armazenamento",
        context={
            "operation": "save_learning_snapshot",
            "sources": {}, "resources": {}, "observations": [],
            "activities": {}, "attempts": [],
            "verified_tenant_context": owner,
        },
    )
    assert result["status"] == "HANDLER_REGISTERED"
    assert result["result"]["status"] == "TENANT_STUDY_STORE_NOT_CONNECTED"
    assert result["execution_authorized"] is False


def test_local_study_cannot_call_remote_tenant_snapshot_write():
    local_owner = TenantContext("local-single-user", "configured-user")
    app = build_standalone_application(
        ecosystem_service=FakeService(),
        trusted_tenant_context=local_owner,
        trusted_identity="configured-user",
    )
    result = app.handle(
        area=ApplicationArea.STUDY,
        task="salvar snapshot local pela API remota",
        context={
            "operation": "save_learning_snapshot",
            "sources": {}, "resources": {}, "observations": [],
            "activities": {}, "attempts": [],
            "verified_tenant_context": local_owner,
        },
    )
    assert result["status"] == "HANDLER_REGISTERED"
    assert result["result"]["status"] == "REMOTE_VERIFIED_TENANT_CONTEXT_REQUIRED"
    assert result["execution_authorized"] is False



def test_remote_cabin_and_central_read_only_use_verified_tenant_state():
    from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState

    with tempfile.TemporaryDirectory() as directory:
        storage = SQLiteTenantStorage(str(Path(directory) / "tenant-state.sqlite3"))
        state = TenantScopedEcosystemState(storage)
        owner_a = TenantContext("tenant-a", "subject-a")
        owner_b = TenantContext("tenant-b", "subject-b")
        local_owner = TenantContext("local-single-user", "configured-user")
        state.save_preferences(owner_a, {"theme": "dark", "locale": "pt-BR"})
        state.save_preferences(owner_b, {"theme": "light", "locale": "en"})
        state.save_notifications(owner_a, [{
            "notification_id": "notice-a",
            "title": "Privado A",
            "message": "Somente tenant A",
        }])
        state.save_notifications(owner_b, [{
            "notification_id": "notice-b",
            "title": "Privado B",
            "message": "Somente tenant B",
        }])

        app = build_standalone_application(
            ecosystem_service=FakeService(),
            strategy_trial_context=local_owner,
            tenant_ecosystem_state_store=state,
            remote_access_required=True,
        )

        for owner, expected_theme, expected_notice, forbidden_notice in (
            (owner_a, "dark", "notice-a", "notice-b"),
            (owner_b, "light", "notice-b", "notice-a"),
        ):
            central = app.handle(
                area=ApplicationArea.CONTROL_CENTER,
                task="consultar preferências",
                context={"verified_tenant_context": owner},
            )
            assert central["status"] == "HANDLER_REGISTERED"
            assert central["result"]["status"] == "TENANT_SCOPED_CENTRAL_PARTIAL"
            assert central["result"]["preferences"]["status"] == "TENANT_SCOPED_AVAILABLE"
            assert central["result"]["preferences"]["scope"] == "TENANT_AND_SUBJECT"
            assert central["result"]["preferences"]["items"]["theme"] == expected_theme
            assert central["execution_authorized"] is False

            cabin = app.handle(
                area=ApplicationArea.COMMAND_CABIN,
                task="consultar notificações",
                context={"verified_tenant_context": owner},
            )
            assert cabin["status"] == "HANDLER_REGISTERED"
            assert cabin["result"]["status"] == "TENANT_SCOPED_CABIN_PARTIAL"
            assert cabin["result"]["notifications"]["scope"] == "TENANT_AND_SUBJECT"
            notification_ids = {
                item["notification_id"] for item in cabin["result"]["notification_items"]
            }
            assert expected_notice in notification_ids
            assert forbidden_notice not in notification_ids
            assert cabin["execution_authorized"] is False

        denied = app.handle(
            area=ApplicationArea.CONTROL_CENTER,
            task="consultar preferências sem identidade",
            context={},
        )
        assert denied["result"]["status"] == "VERIFIED_REQUEST_TENANT_CONTEXT_REQUIRED"
        assert denied["execution_authorized"] is False


def test_remote_analysis_does_not_trust_caller_filters_ok_assertion():
    owner = TenantContext("tenant-remote", "subject-remote")

    class AnalyzerSpy:
        def __init__(self):
            self.received = None

        def analyze(self, **kwargs):
            self.received = kwargs
            return {"status": "ANALYZED", "execution_authorized": False}

    analyzer = AnalyzerSpy()
    app = build_standalone_application(
        ecosystem_service=FakeService(),
        market_analyzer=analyzer,
        remote_access_required=True,
    )
    result = app.handle(
        area=ApplicationArea.ANALYSIS,
        task="analisar EURUSD",
        context={
            "operation": "analyze",
            "symbol": "EURUSD",
            "timeframe": "5m",
            "confirmed": True,
            "filters_ok": True,
            "verified_tenant_context": owner,
        },
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert analyzer.received["filters_ok"] is False
    assert analyzer.received["decision_context"] == owner
    assert result["execution_authorized"] is False


def test_remote_memory_reads_only_verified_request_subject_and_never_local_fallback(tmp_path):
    local_owner = TenantContext("local-single-user", "local-subject")
    remote_owner = TenantContext("tenant-remote", "remote-subject")
    memory_store = TenantScopedDecisionMemory(
        SQLiteTenantStorage(str(tmp_path / "tenant-decision-memory.sqlite3"))
    )
    service = EcosystemService(
        tenant_decision_memory=memory_store,
        default_tenant_context=local_owner,
        legacy_decision_history_disabled=True,
    )
    local_record = DecisionRecord(
        decision_id="local-only", created_at="2026-12-18T00:00:00Z",
        symbol="EURUSD", timeframe="M5", signal="AGUARDAR", score=50,
        confirmed=False, reason="local",
    )
    remote_record = DecisionRecord(
        decision_id="remote-only", created_at="2026-12-18T00:01:00Z",
        symbol="GBPUSD", timeframe="M15", signal="AGUARDAR", score=45,
        confirmed=False, reason="remote",
    )
    memory_store.save(local_owner, local_record)
    memory_store.save(remote_owner, remote_record)
    app = build_standalone_application(
        ecosystem_service=service,
        trusted_identity="local-subject",
        trusted_tenant_context=local_owner,
        remote_access_required=True,
    )

    remote_result = app.handle(
        area=ApplicationArea.MEMORY,
        task="consultar memória",
        context={"operation": "history", "verified_tenant_context": remote_owner},
    )
    assert remote_result["result"]["status"] == "TENANT_MEMORY_AVAILABLE"
    assert [item["decision_id"] for item in remote_result["result"]["records"]] == ["remote-only"]

    missing_context_result = app.handle(
        area=ApplicationArea.MEMORY,
        task="consultar memória",
        context={"operation": "history"},
    )
    assert missing_context_result["result"]["status"] == "VERIFIED_REQUEST_TENANT_CONTEXT_REQUIRED"
    assert missing_context_result["result"]["execution_authorized"] is False
