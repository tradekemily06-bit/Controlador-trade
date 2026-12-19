"""Wire existing read-only services to the one shared intelligence instance.

All identities and fiscal owner keys are injected by trusted server setup.
They are never accepted from an area request. Missing dependencies remain
NOT_CONNECTED rather than being replaced by demo data.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from assistant.chat_service import EcosystemAssistant
from analysis.historical_trial_evaluator import evaluate_and_record_trial
from analysis.versioned_strategy_replay import evaluate_registered_strategy_trial
from analysis.net_return_robustness import evaluate_cost_adjusted_robustness
from analysis.position_sizing import calculate_research_position_size
from analysis.forecast_calibration import evaluate_forecast_calibration
from analysis.tenant_decision_analytics import summarize_tenant_decisions, build_tenant_decision_report
from core.senior_context_orchestrator import SeniorContextInput
from core.unified_intelligence import ApplicationArea, UnifiedIntelligence
from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
from finance.fiscal_pending_queue import FiscalPendingQueue
from finance.fiscal_reserve import FiscalReserve
from finance.tenant_fiscal_store import TenantFiscalStoreFactory
from security.tenant_context import TenantContext
from integration.unified_ecosystem_application import UnifiedEcosystemApplication


def _plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return _plain(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


def build_standalone_application(
    *,
    ecosystem_service: Any,
    fiscal_reserve: FiscalReserve | None = None,
    fiscal_owner_id: str | None = None,
    foreign_pending: FiscalPendingQueue | None = None,
    domestic_pending: FiscalDomesticPendingQueue | None = None,
    assistant: EcosystemAssistant | None = None,
    trusted_identity: str | None = None,
    trusted_tenant_context: TenantContext | None = None,
    intelligence: UnifiedIntelligence | None = None,
    market_analyzer: Any | None = None,
    market_data_registry: Any | None = None,
    market_analysis_context: Any | None = None,
    economic_calendar_store: Any | None = None,
    strategy_trial_ledger: Any | None = None,
    strategy_trial_context: Any | None = None,
    market_snapshot_store: Any | None = None,
    operation_learning_store: Any | None = None,
    tenant_learning_state_store: Any | None = None,
    tenant_fiscal_store_factory: TenantFiscalStoreFactory | None = None,
    tenant_ecosystem_state_store: Any | None = None,
    remote_access_required: bool = False,
) -> UnifiedEcosystemApplication:
    """Compose seven visible areas and internal capabilities around one shared intelligence coordinator.

    This factory is read-only with respect to trading and fiscal records.
    Fiscal write workflows require separate authenticated application actions.
    """
    if ecosystem_service is None:
        raise ValueError("ecosystem_service is required")
    if tenant_ecosystem_state_store is not None and not all(
        callable(getattr(tenant_ecosystem_state_store, name, None))
        for name in ("load_preferences", "load_notifications")
    ):
        raise TypeError("tenant ecosystem state store must expose scoped preference and notification readers")
    if fiscal_reserve is not None and (
        not isinstance(fiscal_owner_id, str) or not fiscal_owner_id.strip()
    ):
        raise ValueError("fiscal_owner_id must come from trusted server configuration")
    if trusted_tenant_context is not None:
        if not isinstance(trusted_tenant_context, TenantContext):
            raise TypeError("trusted_tenant_context must be a verified TenantContext")
        if (
            trusted_tenant_context.tenant_id != "local-single-user"
            or not isinstance(trusted_identity, str)
            or trusted_tenant_context.subject_id.casefold() != trusted_identity.strip().casefold()
        ):
            raise PermissionError("local assistant context must match the server-configured single-user identity")

    senior_context = getattr(ecosystem_service, "senior_context", None)
    intelligence = intelligence or (UnifiedIntelligence(senior_context=senior_context) if senior_context is not None else UnifiedIntelligence())
    app = UnifiedEcosystemApplication(intelligence=intelligence)
    app.market_data_provider_status = "REGISTERED_NOT_TESTED" if market_analyzer is not None else "NOT_CONFIGURED"
    app.market_data_registry = market_data_registry

    def missing_verified_remote_context(context: Mapping[str, Any]) -> bool:
        if not remote_access_required:
            return False
        request_context = context.get("verified_tenant_context")
        return not (
            isinstance(request_context, TenantContext)
            and request_context.tenant_id != "local-single-user"
        )

    def remote_context_required_response() -> dict[str, Any]:
        return {
            "status": "VERIFIED_REQUEST_TENANT_CONTEXT_REQUIRED",
            "execution_authorized": False,
        }

    def tenant_decision_records(context: TenantContext | None, *, limit: int = 2000):
        """Load only records belonging to the trusted tenant/subject context."""
        if context is None:
            return None
        store = getattr(ecosystem_service, "tenant_decision_memory", None)
        loader = getattr(store, "load", None)
        if not callable(loader):
            return None
        return loader(context, limit=limit)

    def tenant_decision_statistics(context: TenantContext | None):
        records = tenant_decision_records(context)
        if records is None:
            return {"status": "TENANT_SCOPED_DECISION_STORE_NOT_CONNECTED"}
        return summarize_tenant_decisions(records)

    def command_cabin(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        request_context = context.get("verified_tenant_context")
        cabin_context = (
            request_context if isinstance(request_context, TenantContext)
            else strategy_trial_context or trusted_tenant_context
        )
        if cabin_context is not None and cabin_context.tenant_id != "local-single-user":
            # Operational telemetry remains unavailable remotely, but the
            # private inbox can be read through the verified tenant/subject store.
            notification_items = (
                tenant_ecosystem_state_store.load_notifications(cabin_context)
                if tenant_ecosystem_state_store is not None else []
            )
            inbox_status = (
                "TENANT_SCOPED_AVAILABLE" if tenant_ecosystem_state_store is not None
                else "TENANT_SCOPED_NOT_CONNECTED"
            )
            inbox_connected = tenant_ecosystem_state_store is not None
            return {
                "status": (
                    "TENANT_SCOPED_CABIN_PARTIAL"
                    if inbox_connected
                    else "TENANT_SCOPED_OPERATIONAL_TELEMETRY_NOT_CONNECTED"
                ),
                "system": {"status": "NOT_CONNECTED"},
                "risk": {"status": "NOT_CONNECTED"},
                "operations": {"status": "NOT_CONNECTED"},
                "notifications": {
                    "status": inbox_status,
                    "count": len(notification_items),
                    "scope": "TENANT_AND_SUBJECT" if inbox_connected else "NOT_AVAILABLE",
                },
                "notification_items": notification_items,
                "health_alerts": [],
                "execution_authorized": False,
            }
        if trusted_identity and cabin_context is None:
            return {
                "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                "execution_authorized": False,
            }
        return _plain({
            "system": ecosystem_service.system_status(),
            "risk": ecosystem_service.risk_status(),
            "operations": ecosystem_service.operational_observability(),
            "notifications": (
                ecosystem_service.notification_summary()
                if callable(getattr(ecosystem_service, "notification_summary", None))
                else {"status": "NOT_CONFIGURED"}
            ),
            "notification_items": (
                ecosystem_service.notification_items(include_info=True)
                if callable(getattr(ecosystem_service, "notification_items", None))
                else []
            ),
            "health_alerts": (
                ecosystem_service.health_alerts()
                if callable(getattr(ecosystem_service, "health_alerts", None))
                else []
            ),
            "execution_authorized": False,
        })

    def analysis(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        operation = str(context.get("operation", "overview")).strip().lower()
        request_context = context.get("verified_tenant_context")
        if isinstance(request_context, TenantContext):
            analysis_context = request_context
        elif strategy_trial_context is not None and strategy_trial_context.tenant_id != "local-single-user":
            analysis_context = strategy_trial_context
        elif trusted_tenant_context is not None and trusted_tenant_context.tenant_id != "local-single-user":
            analysis_context = trusted_tenant_context
        elif trusted_identity:
            analysis_context = None
        else:
            analysis_context = strategy_trial_context or trusted_tenant_context
        if operation in {"statistics", "performance"}:
            if analysis_context is not None:
                statistics = tenant_decision_statistics(analysis_context)
                status = (
                    "TENANT_SCOPED_STATISTICS_AVAILABLE"
                    if statistics.get("scope") == "TENANT_AND_SUBJECT"
                    else statistics.get("status", "TENANT_SCOPED_DECISION_STORE_NOT_CONNECTED")
                )
            elif trusted_identity:
                statistics = {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED"}
                status = statistics["status"]
            else:
                statistics = ecosystem_service.statistics()
                status = "STATISTICS_AVAILABLE"
            return _plain({
                "statistics": statistics,
                "reporting_status": status,
                "execution_authorized": False,
            })
        if operation in {"reports", "report", "export"}:
            limit = context.get("limit", 1000)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
                raise ValueError("limit must be an integer from 1 to 1000")
            if analysis_context is not None:
                records = tenant_decision_records(analysis_context, limit=2000)
                if records is None:
                    return {"status": "TENANT_SCOPED_DECISION_STORE_NOT_CONNECTED", "execution_authorized": False}
                report = build_tenant_decision_report(records, limit=limit)
                return _plain({
                    "report": report,
                    "reporting_status": "TENANT_SCOPED_DECISION_REPORT_READY",
                    "execution_authorized": False,
                })
            if trusted_identity:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            report_builder = getattr(ecosystem_service, "decision_report", None)
            if not callable(report_builder):
                return {"status": "REPORT_NOT_CONNECTED", "execution_authorized": False}
            return _plain({
                "report": report_builder(limit=limit),
                "reporting_status": "DECISION_REPORT_READY",
                "execution_authorized": False,
            })
        if operation in {"news", "market_news"}:
            if isinstance(request_context, TenantContext) and request_context.tenant_id != "local-single-user":
                return {
                    "status": "TENANT_SCOPED_NEWS_NOT_CONNECTED",
                    "news": [],
                    "execution_authorized": False,
                }
            limit = context.get("limit", 10)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
                raise ValueError("limit must be an integer from 1 to 50")
            return _plain({
                "news": ecosystem_service.news_status(limit=limit),
                "execution_authorized": False,
            })
        if operation in {"economic_calendar", "calendar"}:
            if economic_calendar_store is None:
                return {
                    "status": "CALENDAR_STORE_NOT_CONFIGURED",
                    "live": False,
                    "execution_authorized": False,
                }
            start_at = context.get("start_at")
            end_at = context.get("end_at")
            limit = context.get("limit", 500)
            if not isinstance(start_at, str) or not isinstance(end_at, str):
                raise ValueError("start_at and end_at must be ISO-8601 timestamps")
            try:
                start_time = datetime.fromisoformat(start_at.strip().replace("Z", "+00:00"))
                end_time = datetime.fromisoformat(end_at.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("calendar range must use ISO-8601 timestamps") from exc
            if (
                start_time.tzinfo is None or start_time.utcoffset() is None
                or end_time.tzinfo is None or end_time.utcoffset() is None
            ):
                raise ValueError("calendar range timestamps must include a timezone")
            if start_time.astimezone(timezone.utc) > end_time.astimezone(timezone.utc):
                raise ValueError("calendar range start_at must not be after end_at")
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
                raise ValueError("limit must be an integer from 1 to 5000")
            events = economic_calendar_store.list_latest(
                start_at=start_at,
                end_at=end_at,
                limit=limit,
            )
            return _plain({
                "status": "STORED_OBSERVATIONS",
                "events": events,
                "live": False,
                "source_refresh": "NOT_REPORTED",
                "execution_authorized": False,
            })
        if market_analyzer is not None:
            symbol = context.get("symbol")
            timeframe = context.get("timeframe", "5m")
            limit = context.get("limit", 120)
            confirmed = context.get("confirmed", False)
            # A remote caller cannot self-attest that market filters passed.
            # Until the server-side analyzer supplies verified filter evidence,
            # tenant requests remain fail-closed regardless of payload.
            filters_ok = (
                False
                if isinstance(request_context, TenantContext)
                and request_context.tenant_id != "local-single-user"
                else context.get("filters_ok", False)
            )
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("symbol é obrigatório para análise")
            result = market_analyzer.analyze(
                symbol=symbol,
                timeframe=timeframe,
                limit=limit,
                confirmed=confirmed,
                filters_ok=filters_ok,
                decision_context=(
                    request_context if isinstance(request_context, TenantContext)
                    else market_analysis_context
                ),
            )
            return _plain(result)
        request = context.get("senior_context_input")
        if isinstance(request, SeniorContextInput):
            assessment = shared.assess_market(request)
            return _plain({
                "assessment": assessment,
                "execution_authorized": False,
                "decision_authority": "NOT_GRANTED",
            })
        return {
            "status": "DATA_PROVIDER_NOT_CONFIGURED",
            "message": "A inteligência está pronta para receber provedores, mas nenhuma fonte de candles foi conectada a este runtime.",
            "execution_authorized": False,
        }

    def study(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        operation = str(context.get("operation", "overview")).strip().lower()
        request_context = context.get("verified_tenant_context")
        # The WSGI boundary inserts this context only after OIDC identity and
        # active tenant membership have been verified. Prefer it for every
        # tenant-owned Study operation; runtime defaults are local fallbacks.
        tenant_trial_context = (
            request_context if isinstance(request_context, TenantContext)
            else strategy_trial_context or trusted_tenant_context
        )
        tenant_study_state = None
        remote_tenant_request = (
            isinstance(request_context, TenantContext)
            and request_context.tenant_id != "local-single-user"
        )
        tenant_study_read_operations = {
            "overview", "attempts", "sources", "learning_sources",
            "resources", "learning_resources", "observations",
            "learning_observations", "activities", "learning_activities",
            "attempts", "learning_attempts",
        }
        if remote_tenant_request:
            if tenant_learning_state_store is None and (
                operation in tenant_study_read_operations or operation == "save_learning_snapshot"
            ):
                return {
                    "status": "TENANT_STUDY_STORE_NOT_CONNECTED",
                    "records": [],
                    "execution_authorized": False,
                    "learning_authorizes_trading": False,
                }
            if tenant_learning_state_store is not None and operation in tenant_study_read_operations:
                tenant_study_state = tenant_learning_state_store.load(request_context)

        if operation == "save_learning_snapshot":
            if not remote_tenant_request:
                return {
                    "status": "REMOTE_VERIFIED_TENANT_CONTEXT_REQUIRED",
                    "execution_authorized": False,
                    "learning_authorizes_trading": False,
                }
            snapshot = {
                "sources": context.get("sources"),
                "resources": context.get("resources"),
                "observations": context.get("observations"),
                "activities": context.get("activities"),
                "attempts": context.get("attempts"),
            }
            # Caller-supplied snapshots cannot forge server-side source verification
            # or knowledge admission normally produced by LearningSourceGate.
            sources = snapshot["sources"]
            observations = snapshot["observations"]
            if not isinstance(sources, dict) or not isinstance(observations, list):
                raise ValueError("Study snapshot sources/observations have invalid shapes")
            for source in sources.values():
                if not isinstance(source, dict):
                    raise ValueError("Study source records must be objects")
                if (
                    str(source.get("status", "")).upper() == "VALIDATED"
                    or source.get("content_verified", False) is not False
                    or source.get("security_checked", False) is not False
                    or source.get("knowledge_validated", False) is not False
                    or source.get("operation_eligible", False) is not False
                ):
                    return {
                        "status": "TRUSTED_STUDY_ASSERTIONS_REJECTED",
                        "reason": "source verification and knowledge admission require server-side validation",
                        "execution_authorized": False,
                        "learning_authorizes_trading": False,
                    }
            for observation in observations:
                if not isinstance(observation, dict):
                    raise ValueError("Study observation records must be objects")
                if observation.get("validated", False) is not False:
                    return {
                        "status": "TRUSTED_STUDY_ASSERTIONS_REJECTED",
                        "reason": "observation validation requires server-side review",
                        "execution_authorized": False,
                        "learning_authorizes_trading": False,
                    }
            tenant_learning_state_store.save(request_context, **snapshot)
            saved_state = tenant_learning_state_store.load(request_context)
            return _plain({
                "status": "TENANT_STUDY_SNAPSHOT_SAVED",
                "scope": "TENANT_AND_SUBJECT",
                "counts": {
                    "sources": len(saved_state["sources"]),
                    "resources": len(saved_state["resources"]),
                    "observations": len(saved_state["observations"]),
                    "activities": len(saved_state["activities"]),
                    "attempts": len(saved_state["attempts"]),
                },
                "execution_authorized": False,
                "learning_authorizes_trading": False,
            })

        if operation in {"overview", "attempts"}:
            if tenant_trial_context is not None:
                list_learning = getattr(operation_learning_store, "list_for_owner", None)
                if callable(list_learning):
                    learning = {
                        "status": "TENANT_OPERATION_LEARNING_AVAILABLE",
                        "records": list_learning(tenant_trial_context, limit=500),
                        "scope": "TENANT_AND_SUBJECT",
                        "execution_authorized": False,
                    }
                else:
                    learning = {
                        "status": "TENANT_SCOPED_LEARNING_STORE_NOT_CONNECTED",
                        "records": [],
                        "scope": "TENANT_AND_SUBJECT",
                        "execution_authorized": False,
                    }
            elif trusted_identity:
                learning = {
                    "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                    "records": [],
                    "execution_authorized": False,
                }
            else:
                learning = ecosystem_service.learning_summary()
            if tenant_study_state is not None:
                learning = {
                    "status": "TENANT_SCOPED_STUDY_AVAILABLE",
                    "study_state": _plain(tenant_study_state),
                    "operation_learning": learning,
                    "execution_authorized": False,
                }
            elif isinstance(request_context, TenantContext) and request_context.tenant_id != "local-single-user":
                learning = {
                    "status": "TENANT_STUDY_STORE_NOT_CONNECTED",
                    "study_state": {},
                    "execution_authorized": False,
                }
        else:
            learning = {}
        if operation in {"decision_history", "decision_memory_history"}:
            if tenant_trial_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "records": [], "execution_authorized": False}
            limit = context.get("limit", 100)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
                raise ValueError("limit must be an integer from 1 to 2000")
            records = tenant_decision_records(tenant_trial_context, limit=limit)
            statistics = (
                summarize_tenant_decisions(records)
                if records is not None
                else {"status": "TENANT_SCOPED_DECISION_STORE_NOT_CONNECTED"}
            )
            return _plain({
                "records": ecosystem_service.tenant_memory_view(tenant_trial_context, limit=limit),
                "statistics": statistics,
                "execution_authorized": False,
            })
        if operation == "record_decision_outcome":
            if tenant_trial_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            decision_id = context.get("decision_id")
            outcome = context.get("outcome")
            if not isinstance(decision_id, str) or not decision_id.strip():
                raise ValueError("decision_id is required")
            updated = ecosystem_service.record_tenant_outcome(
                tenant_trial_context, decision_id, outcome
            )
            records = tenant_decision_records(tenant_trial_context, limit=2000)
            statistics = (
                summarize_tenant_decisions(records)
                if records is not None
                else {"status": "TENANT_SCOPED_DECISION_STORE_NOT_CONNECTED"}
            )
            return _plain({
                "record": updated,
                "statistics": statistics,
                "execution_authorized": False,
                "outcome_source": "MANUAL_STUDY",
            })
        if operation == "evaluate_forecast_calibration":
            result = evaluate_forecast_calibration(
                forecasts=context.get("forecasts"),
                outcome_basis=context.get("outcome_basis"),
                minimum_samples=context.get("minimum_samples", 60),
                bins=context.get("bins", 10),
            )
            result["integration_status"] = "STUDY_RESEARCH_CALIBRATION"
            result["persistence_status"] = "NOT_RECORDED"
            result["execution_authorized"] = False
            result["promotion_allowed"] = False
            return _plain(result)
        if operation == "calculate_research_position_size":
            try:
                result = calculate_research_position_size(
                    specification=context.get("instrument_specification"),
                    account_equity=context.get("account_equity"),
                    risk_percent=context.get("risk_percent"),
                    entry_price=context.get("entry_price"),
                    stop_price=context.get("stop_price"),
                    available_margin=context.get("available_margin"),
                    round_trip_cost_per_lot_account_currency=context.get("round_trip_cost_per_lot_account_currency"),
                    cost_source_id=context.get("cost_source_id"),
                    cost_observed_at=context.get("cost_observed_at"),
                    adverse_slippage_ticks=context.get("adverse_slippage_ticks", 0.0),
                    gap_buffer_ticks=context.get("gap_buffer_ticks", 0.0),
                    existing_open_risk_account_currency=context.get("existing_open_risk_account_currency"),
                    portfolio_risk_cap_percent=context.get("portfolio_risk_cap_percent", 100.0),
                )
                result["integration_status"] = "STUDY_RESEARCH_OPERATION"
                return _plain(result)
            except (TypeError, ValueError) as exc:
                return {
                    "status": "INSUFFICIENT_OR_INVALID_RISK_INPUTS",
                    "reason": str(exc),
                    "execution_authorized": False,
                    "order_submitted": False,
                    "research_only": True,
                }
        if operation == "evaluate_cost_adjusted_robustness":
            if tenant_trial_context is None:
                return {
                    "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                    "execution_authorized": False,
                    "promotion_allowed": False,
                }
            result = evaluate_cost_adjusted_robustness(
                selection_periods=context.get("selection_periods"),
                out_of_sample_periods=context.get("out_of_sample_periods"),
                benchmark_net_returns=context.get("benchmark_net_returns"),
                benchmark_costs_included=context.get("benchmark_costs_included") is True,
                selection_trial_sharpes_net=context.get("selection_trial_sharpes_net"),
                selected_trial_index=context.get("selected_trial_index"),
                effective_num_trials=context.get("effective_num_trials"),
                num_trials=context.get("num_trials"),
                trade_count=context.get("trade_count"),
                periods_per_year=context.get("periods_per_year"),
                stress_cost_multiplier=context.get("stress_cost_multiplier", 2.0),
                bootstrap_paths=context.get("bootstrap_paths", 500),
                block_size=context.get("block_size", 10),
                seed=context.get("seed", 42),
            )
            experiment_id = context.get("experiment_id")
            assessment_id = context.get("assessment_id")
            persist = getattr(strategy_trial_ledger, "record_robustness_assessment", None)
            if (
                callable(persist)
                and isinstance(experiment_id, str) and experiment_id.strip()
                and isinstance(assessment_id, str) and assessment_id.strip()
            ):
                result["persistence"] = persist(
                    tenant_trial_context,
                    experiment_id=experiment_id,
                    assessment_id=assessment_id,
                    result=result,
                )
                result["persistence_status"] = result["persistence"]["status"]
            elif not isinstance(experiment_id, str) or not experiment_id.strip() or not isinstance(assessment_id, str) or not assessment_id.strip():
                result["persistence_status"] = "NOT_RECORDED_IDENTIFIERS_REQUIRED"
            else:
                result["persistence_status"] = "PERSISTENCE_NOT_SUPPORTED"
            result["execution_authorized"] = False
            result["promotion_allowed"] = False
            return _plain(result)
        if operation == "evaluate_registered_strategy_trial":
            if strategy_trial_ledger is None:
                return {"status": "STRATEGY_TRIAL_LEDGER_NOT_CONFIGURED", "execution_authorized": False}
            if tenant_trial_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            phase = str(context.get("phase", "")).strip().upper()
            if phase not in {"SELECTION", "HOLDOUT"}:
                raise ValueError("phase must be SELECTION or HOLDOUT")
            result = evaluate_registered_strategy_trial(
                ledger=strategy_trial_ledger,
                tenant_context=tenant_trial_context,
                phase=phase,
                experiment_id=context.get("experiment_id"),
                trial_id=context.get("trial_id"),
                strategy_version=context.get("strategy_version"),
                dataset_id=context.get("dataset_id"),
                candles_payload=context.get("candles"),
                take_profit_distance=context.get("take_profit_distance"),
                stop_loss_distance=context.get("stop_loss_distance"),
                instrument_specification=context.get("instrument_specification"),
                trade_cost_inputs=context.get("trade_cost_inputs"),
            )
            return _plain(result)
        if operation == "evaluate_registered_snapshot_trial":
            if strategy_trial_ledger is None:
                return {"status": "STRATEGY_TRIAL_LEDGER_NOT_CONFIGURED", "execution_authorized": False}
            if tenant_trial_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            if market_snapshot_store is None:
                return {"status": "MARKET_SNAPSHOT_STORE_NOT_CONFIGURED", "execution_authorized": False}
            snapshot_id = context.get("snapshot_id")
            if not isinstance(snapshot_id, str) or not snapshot_id.strip():
                raise ValueError("snapshot_id is required")
            snapshot = market_snapshot_store.get(tenant_trial_context, snapshot_id)
            if snapshot is None:
                return {"status": "MARKET_SNAPSHOT_NOT_FOUND", "execution_authorized": False}
            candles_payload = snapshot["payload"]["candles"]
            if len(candles_payload) < 30:
                return {
                    "status": "INSUFFICIENT_SNAPSHOT_HISTORY",
                    "required_candles": 30,
                    "available_candles": len(candles_payload),
                    "execution_authorized": False,
                }
            phase = str(context.get("phase", "")).strip().upper()
            if phase not in {"SELECTION", "HOLDOUT"}:
                raise ValueError("phase must be SELECTION or HOLDOUT")
            result = evaluate_registered_strategy_trial(
                ledger=strategy_trial_ledger,
                tenant_context=tenant_trial_context,
                phase=phase,
                experiment_id=context.get("experiment_id"),
                trial_id=context.get("trial_id"),
                strategy_version=context.get("strategy_version"),
                dataset_id=snapshot_id,
                candles_payload=candles_payload,
                take_profit_distance=context.get("take_profit_distance"),
                stop_loss_distance=context.get("stop_loss_distance"),
                instrument_specification=context.get("instrument_specification"),
                trade_cost_inputs=context.get("trade_cost_inputs"),
            )
            result["data_provenance"]["persisted_market_snapshot"] = {
                "snapshot_id": snapshot["snapshot_id"],
                "source_id": snapshot["source_id"],
                "symbol": snapshot["symbol"],
                "timeframe": snapshot["timeframe"],
                "payload_sha256": snapshot["payload_sha256"],
                "provenance_status": snapshot["provenance_status"],
            }
            result["research_limitations"].append(
                "The replay uses an immutable server-stored snapshot, but provider authenticity and independent candle verification are not established."
            )
            return _plain(result)
        if operation == "evaluate_historical_trial":
            if strategy_trial_ledger is None:
                return {"status": "STRATEGY_TRIAL_LEDGER_NOT_CONFIGURED", "execution_authorized": False}
            if tenant_trial_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            phase = str(context.get("phase", "")).strip().upper()
            if phase not in {"SELECTION", "HOLDOUT"}:
                raise ValueError("phase must be SELECTION or HOLDOUT")
            result = evaluate_and_record_trial(
                ledger=strategy_trial_ledger,
                tenant_context=tenant_trial_context,
                phase=phase,
                experiment_id=context.get("experiment_id"),
                trial_id=context.get("trial_id"),
                strategy_version=context.get("strategy_version"),
                dataset_id=context.get("dataset_id"),
                candles_payload=context.get("candles"),
                decisions_payload=context.get("decisions"),
                take_profit_distance=context.get("take_profit_distance"),
                stop_loss_distance=context.get("stop_loss_distance"),
                instrument_specification=context.get("instrument_specification"),
                trade_cost_inputs=context.get("trade_cost_inputs"),
            )
            return _plain(result)
        if operation in {"cost_adjusted_robustness_history", "robustness_assessment_history"}:
            if strategy_trial_ledger is None or tenant_trial_context is None:
                return {
                    "status": "STRATEGY_TRIAL_LEDGER_NOT_CONFIGURED",
                    "assessments": [],
                    "execution_authorized": False,
                    "promotion_allowed": False,
                }
            experiment_id = context.get("experiment_id")
            if not isinstance(experiment_id, str) or not experiment_id.strip():
                raise ValueError("experiment_id is required")
            list_assessments = getattr(strategy_trial_ledger, "list_robustness_assessments", None)
            if not callable(list_assessments):
                return {
                    "status": "PERSISTENCE_NOT_SUPPORTED",
                    "assessments": [],
                    "execution_authorized": False,
                    "promotion_allowed": False,
                }
            return _plain({
                "status": "RECORDED_ASSESSMENTS",
                "assessments": list_assessments(
                    tenant_trial_context,
                    experiment_id,
                    limit=context.get("limit", 100),
                ),
                "execution_authorized": False,
                "promotion_allowed": False,
            })
        if operation in {"strategy_trials", "strategy_trial_history"}:
            if strategy_trial_ledger is None:
                return {"status": "STRATEGY_TRIAL_LEDGER_NOT_CONFIGURED", "execution_authorized": False}
            experiment_id = context.get("experiment_id")
            if not isinstance(experiment_id, str) or not experiment_id.strip():
                raise ValueError("experiment_id é obrigatório")
            # The strategy-trial endpoint receives a middleware-verified
            # request context for the requested experiment. Unlike the local
            # default context used by overview/history, this verified context
            # must remain the owner of remote experiment records.
            trial_owner_context = (
                request_context if isinstance(request_context, TenantContext)
                else tenant_trial_context
            )
            if trial_owner_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            return _plain({
                "strategy_trials": strategy_trial_ledger.list_experiment(
                    trial_owner_context, experiment_id
                ),
                "execution_authorized": False,
            })
        if operation in {"record_selection_trial", "record_holdout_evaluation"}:
            if strategy_trial_ledger is None:
                return {"status": "STRATEGY_TRIAL_LEDGER_NOT_CONFIGURED", "execution_authorized": False}
            if tenant_trial_context is None:
                return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
            if operation == "record_selection_trial":
                result = strategy_trial_ledger.record_selection_trial(tenant_trial_context, **{
                    key: context.get(key) for key in (
                        "experiment_id", "trial_id", "strategy_version", "dataset_id",
                        "dataset_fingerprint", "window_start", "window_end", "evaluated_at", "metrics",
                    )
                })
            else:
                result = strategy_trial_ledger.record_holdout_evaluation(tenant_trial_context, **{
                    key: context.get(key) for key in (
                        "experiment_id", "trial_id", "strategy_version", "dataset_id",
                        "dataset_fingerprint", "window_start", "window_end", "evaluated_at", "metrics",
                    )
                })
            return _plain({"strategy_trial": result, "execution_authorized": False})
        if operation in {"replay", "laboratory_replay"}:
            cases = context.get("cases")
            if not isinstance(cases, list) or not cases or len(cases) > 100:
                raise ValueError("cases deve ser uma lista com 1 a 100 cenários")
            if remote_tenant_request:
                replay_for_tenant = getattr(ecosystem_service, "replay_for_tenant", None)
                if not callable(replay_for_tenant):
                    return {
                        "status": "TENANT_SCOPED_REPLAY_NOT_CONNECTED",
                        "execution_authorized": False,
                        "promotion_allowed": False,
                    }
                replay_result = replay_for_tenant(cases, request_context)
            else:
                replay = getattr(ecosystem_service, "replay", None)
                if not callable(replay):
                    return {"status": "NOT_CONFIGURED", "execution_authorized": False}
                replay_result = replay(cases)
            return _plain({
                "replay": replay_result,
                "execution_authorized": False,
                "promotion_allowed": False,
            })
        if operation in {"sources", "learning_sources"}:
            payload = (
                {"learning_sources": _plain(list(tenant_study_state["sources"].values()))}
                if tenant_study_state is not None
                else {"learning_sources": ecosystem_service.learning_sources_view()}
            )
        elif operation in {"resources", "learning_resources"}:
            payload = (
                {"resources": _plain(list(tenant_study_state["resources"].values()))}
                if tenant_study_state is not None
                else {"resources": ecosystem_service.learning_resources_view()}
            )
        elif operation in {"observations", "learning_observations"}:
            payload = (
                {"observations": _plain(tenant_study_state["observations"])}
                if tenant_study_state is not None
                else {"observations": ecosystem_service.learning_observations_view()}
            )
        elif operation in {"activities", "learning_activities"}:
            payload = {
                "activities": (
                    _plain(list(tenant_study_state["activities"].values()))
                    if tenant_study_state is not None
                    else ecosystem_service.learning_activities_view()
                ),
                "professor_uses_validated_knowledge_only": True,
            }
        elif operation in {"attempts", "learning_attempts"}:
            payload = {
                "attempts": (
                    _plain(tenant_study_state["attempts"])
                    if tenant_study_state is not None
                    else learning.get("attempts", [])
                ),
                "professor_uses_validated_knowledge_only": True,
            }
        else:
            if tenant_trial_context is not None:
                statistics = tenant_decision_statistics(tenant_trial_context)
            elif trusted_identity:
                statistics = {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED"}
            else:
                statistics = ecosystem_service.statistics()
            payload = {"learning": learning, "statistics": statistics}
        return _plain({
            **payload,
            "curriculum": [
                {
                    "module_id": module.module_id,
                    "title": module.title,
                    "domain": module.domain.value,
                    "stage": module.stage.value,
                    "execution_authorized": False,
                }
                for module in shared.curriculum.modules
            ],
            "execution_authorized": False,
        })

    def memory(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        operation = str(context.get("operation", "overview")).strip().lower()
        request_context = context.get("verified_tenant_context")
        memory_context = (
            request_context if isinstance(request_context, TenantContext)
            else strategy_trial_context or trusted_tenant_context
        )
        limit = context.get("limit", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise ValueError("limit must be an integer from 1 to 2000")

        if operation in {"overview", "history", "decisions", "statistics", "learning"}:
            if memory_context is None:
                # The local single-user simulation may inspect its own local
                # memory view. A configured identity without tenant context
                # must fail closed rather than falling back to shared data.
                if trusted_identity:
                    return {
                        "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                        "records": [],
                        "execution_authorized": False,
                    }
                local_view = getattr(ecosystem_service, "memory_view", None)
                records = local_view(limit=limit) if callable(local_view) else []
                return _plain({
                    "status": "LOCAL_SINGLE_USER_SIMULATION",
                    "scope": "LOCAL_SINGLE_USER",
                    "records": records,
                    "execution_authorized": False,
                })

            tenant_view = getattr(ecosystem_service, "tenant_memory_view", None)
            if not callable(tenant_view):
                return {
                    "status": "TENANT_MEMORY_STORE_NOT_CONNECTED",
                    "records": [],
                    "execution_authorized": False,
                }
            records = tenant_view(memory_context, limit=limit)
            # Do not attach legacy/global statistics or learning summaries
            # to a tenant-scoped response. They require their own tenant-scoped
            # adapters before they can safely be exposed here.
            return _plain({
                "status": "TENANT_MEMORY_AVAILABLE",
                "scope": "TENANT_SCOPED",
                "records": records,
                "record_count": len(records),
                "statistics": {"status": "TENANT_SCOPED_ADAPTER_REQUIRED"},
                "learning": {"status": "TENANT_SCOPED_ADAPTER_REQUIRED"},
                "execution_authorized": False,
            })

        if operation == "record_decision_outcome":
            if memory_context is None:
                return {
                    "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                    "execution_authorized": False,
                }
            decision_id = context.get("decision_id")
            outcome = context.get("outcome")
            if not isinstance(decision_id, str) or not decision_id.strip():
                raise ValueError("decision_id is required")
            record_outcome = getattr(ecosystem_service, "record_tenant_outcome", None)
            if not callable(record_outcome):
                return {
                    "status": "TENANT_MEMORY_STORE_NOT_CONNECTED",
                    "execution_authorized": False,
                }
            updated = record_outcome(memory_context, decision_id, outcome)
            return _plain({
                "status": "OUTCOME_RECORDED",
                "record": updated,
                "execution_authorized": False,
                "outcome_source": "MANUAL_MEMORY_REVIEW",
            })

        return {
            "status": "UNSUPPORTED_MEMORY_OPERATION",
            "execution_authorized": False,
        }

    def fiscal(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        request_context = context.get("verified_tenant_context")
        # Remote tenant identity is supplied only by the authenticated WSGI
        # boundary. It must override the local single-user runtime context.
        # Plain tenant_context remains untrusted request data.
        fiscal_context = (
            request_context if isinstance(request_context, TenantContext)
            else strategy_trial_context or trusted_tenant_context
        )
        if fiscal_context is not None and fiscal_context.tenant_id != "local-single-user":
            if tenant_fiscal_store_factory is None:
                return {
                    "status": "TENANT_FISCAL_STORE_NOT_CONNECTED",
                    "execution_authorized": False,
                }
            repositories = tenant_fiscal_store_factory.get(fiscal_context)
            return _plain({
                "scope": "TENANT_AND_SUBJECT",
                "reserve": repositories.reserve.summary(repositories.owner_id),
                "foreign_pending": repositories.foreign_pending.summary(repositories.owner_id),
                "domestic_pending": repositories.domestic_pending.summary(repositories.owner_id),
                "tax_calculation_authorized": False,
                "execution_authorized": False,
            })
        if trusted_identity and fiscal_context is None:
            return {
                "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                "execution_authorized": False,
            }
        if fiscal_reserve is None or not fiscal_owner_id:
            return {"status": "NOT_CONFIGURED", "execution_authorized": False}
        return _plain({
            "scope": "LOCAL_SINGLE_USER",
            "reserve": fiscal_reserve.summary(fiscal_owner_id),
            "foreign_pending": (
                foreign_pending.summary(fiscal_owner_id)
                if foreign_pending is not None else {"status": "NOT_CONFIGURED"}
            ),
            "domestic_pending": (
                domestic_pending.summary(fiscal_owner_id)
                if domestic_pending is not None else {"status": "NOT_CONFIGURED"}
            ),
            "tax_calculation_authorized": False,
            "execution_authorized": False,
        })

    def ecosystem_assistant(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        if assistant is None:
            return {"status": "NOT_CONFIGURED", "execution_authorized": False}
        request_context = context.get("verified_tenant_context")
        # A verified remote request is self-scoped: it must not depend on the
        # unrelated local single-user identity or local fiscal owner. Those
        # legacy settings are required only for the local simulation path.
        if isinstance(request_context, TenantContext) and request_context.tenant_id != "local-single-user":
            assistant_context = request_context
        else:
            if not trusted_identity or not fiscal_owner_id:
                return {"status": "TRUSTED_IDENTITY_NOT_CONFIGURED", "execution_authorized": False}
            assistant_context = trusted_tenant_context or strategy_trial_context
            if assistant_context is None:
                assistant_context = TenantContext("local-single-user", trusted_identity)
        if assistant_context is None:
            return {"status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED", "execution_authorized": False}
        if assistant_context.tenant_id != "local-single-user":
            if tenant_fiscal_store_factory is None:
                return {"status": "TENANT_FISCAL_STORE_NOT_CONNECTED", "execution_authorized": False}
            result = assistant.ask_tenant(
                assistant_context,
                tenant_fiscal_store_factory,
                task,
                cid=context.get("conversation_id"),
            )
            return _plain({**result, "execution_authorized": False})
        intelligence_route = shared.route(
            area=ApplicationArea.ECOSYSTEM_ASSISTANT, task=task
        )
        architecture = shared.architecture_status()
        result = assistant.ask(
            identity=assistant_context,
            message=task,
            fiscal_owner_id=fiscal_owner_id,
            cid=context.get("conversation_id"),
            shared_intelligence_context={
                "architecture": architecture["architecture"],
                "area": intelligence_route.area.value,
                "selected_capabilities": list(intelligence_route.selected_capabilities),
                "shared_capabilities": architecture["shared_capabilities"],
                "internal_knowledge": architecture["internal_knowledge"],
            },
        )
        return _plain({**result, "execution_authorized": False})

    def control_center(task: str, context: Mapping[str, Any], shared: UnifiedIntelligence):
        if missing_verified_remote_context(context):
            return remote_context_required_response()
        request_context = context.get("verified_tenant_context")
        center_context = (
            request_context if isinstance(request_context, TenantContext)
            else strategy_trial_context or trusted_tenant_context
        )
        if center_context is not None and center_context.tenant_id != "local-single-user":
            # Only preferences belonging to the verified request subject may
            # be returned. Provider credentials/connections remain disconnected.
            preferences = (
                tenant_ecosystem_state_store.load_preferences(center_context)
                if tenant_ecosystem_state_store is not None
                else None
            )
            tenant_preferences_connected = tenant_ecosystem_state_store is not None
            return {
                "status": (
                    "TENANT_SCOPED_CENTRAL_PARTIAL"
                    if tenant_preferences_connected
                    else "TENANT_SCOPED_CENTRAL_SERVICES_NOT_CONNECTED"
                ),
                "connections": {"status": "TENANT_SCOPED_NOT_CONNECTED", "items": []},
                "preferences": {
                    "status": "TENANT_SCOPED_AVAILABLE" if preferences is not None else (
                        "TENANT_SCOPED_EMPTY" if tenant_preferences_connected else "TENANT_SCOPED_NOT_CONNECTED"
                    ),
                    "items": preferences or {},
                    "scope": "TENANT_AND_SUBJECT" if tenant_preferences_connected else "NOT_AVAILABLE",
                },
                "market_data_providers": {"status": "TENANT_SCOPED_NOT_CONNECTED", "count": 0},
                "saas": {"status": "PLATFORM_FOUNDATION"},
                "execution_authorized": False,
            }
        if trusted_identity and center_context is None:
            return {
                "status": "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED",
                "execution_authorized": False,
            }
        return _plain({
            "connections": ecosystem_service.connections(),
            "saas": ecosystem_service.saas_status(),
            "preferences": (
                ecosystem_service.get_preferences()
                if callable(getattr(ecosystem_service, "get_preferences", None))
                else {"status": "NOT_CONFIGURED"}
            ),
            "market_data_providers": (
                market_data_registry.status()
                if market_data_registry is not None else {"status": "NOT_CONFIGURED", "count": 0}
            ),
            "execution_authorized": False,
        })

    app.register_handler(ApplicationArea.COMMAND_CABIN, command_cabin)
    app.register_handler(ApplicationArea.ANALYSIS, analysis)
    app.register_handler(ApplicationArea.STUDY, study)
    app.register_handler(ApplicationArea.MEMORY, memory)
    # Register every visible area even when a dependency is absent. The handler
    # returns an explicit NOT_CONFIGURED state instead of making the area vanish
    # from dispatch or appear as an unknown route.
    app.register_handler(ApplicationArea.TAX_RESERVE, fiscal)
    app.register_handler(ApplicationArea.ECOSYSTEM_ASSISTANT, ecosystem_assistant)
    app.register_handler(ApplicationArea.CONTROL_CENTER, control_center)
    return app
