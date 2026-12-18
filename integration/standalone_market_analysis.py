"""Read-only, broker-neutral market analysis for the standalone application."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Callable

from security.tenant_context import TenantContext

from analysis.decision_record import DecisionRecord
from analysis.recommendation_evidence_gate import assess_recommendation_evidence

from analysis.pipeline import StrategyPipeline
from core.decision_engine import DecisionEngine
from core.market_data_runtime_integrity import MarketDataRuntimeIntegrity
from core.p23_market_data_integrity import MarketDataIntegrity
from core.risk_manager import RiskManager
from core.senior_analysis_gate import SeniorAnalysisGate
from core.senior_context_orchestrator import SeniorContextInput
from core.senior_risk_reasoning import RiskDomain, RiskObservation
from core.signal_quality import SignalQualityEvaluator
from core.live_orchestrator import TradingOrchestrator
from core.unified_intelligence import UnifiedIntelligence
from core.p122_broker_market_data import BrokerMarketDataSnapshot
from data.feed import MarketDataFeed, MarketDataProvider, MarketDataRequest
from data.models import Candle
from data.timeframes import get_timeframe_interval, normalize_timeframe


def _closed_candle_attestation(
    candles: Any,
    timeframe: str,
    received_at: datetime,
) -> dict[str, Any]:
    """Attest an intraday candle only after its normalized open-time interval elapsed."""
    if not isinstance(candles, (list, tuple)) or not candles:
        return {"closed": False, "reason": "NO_CANDLES"}
    if not isinstance(received_at, datetime) or received_at.tzinfo is None or received_at.utcoffset() is None:
        return {"closed": False, "reason": "RECEIPT_TIMESTAMP_UNVERIFIED"}
    try:
        interval = get_timeframe_interval(timeframe)
        latest = candles[-1]
        opened_at = latest.timestamp
        if not isinstance(opened_at, datetime) or opened_at.tzinfo is None or opened_at.utcoffset() is None:
            return {"closed": False, "reason": "CANDLE_TIMESTAMP_UNVERIFIED"}
        # Daily and weekly bars require a provider/session calendar attestation.
        if interval.total_seconds() >= 86400:
            return {"closed": False, "reason": "SESSION_CALENDAR_ATTESTATION_REQUIRED"}
        closed_at = opened_at + interval
        closed = closed_at <= received_at.astimezone(timezone.utc)
        return {
            "closed": closed,
            "reason": "CLOSED_INTERVAL_ELAPSED" if closed else "CURRENT_CANDLE_STILL_OPEN",
            "candle_open_at": opened_at.astimezone(timezone.utc).isoformat(),
            "candle_close_at": closed_at.astimezone(timezone.utc).isoformat(),
            "received_at": received_at.astimezone(timezone.utc).isoformat(),
            "method": "OPEN_TIMESTAMP_PLUS_FIXED_INTRADAY_INTERVAL",
        }
    except Exception:
        return {"closed": False, "reason": "CANDLE_CLOSE_ATTESTATION_ERROR"}


def _verified_provider_health(
    provider_status_provider: Callable[[], dict[str, Any]] | None,
    provider_id: str | None,
) -> tuple[bool, dict[str, Any]]:
    health: dict[str, Any] = {
        "status": "NOT_CONFIGURED",
        "provider_id": provider_id,
    }
    if provider_status_provider is None or provider_id is None:
        return False, health
    try:
        registry_status = provider_status_provider()
        providers = registry_status.get("providers", []) if isinstance(registry_status, dict) else []
        matched = next(
            (
                item for item in providers
                if isinstance(item, dict)
                and item.get("provider_id") == provider_id
                and item.get("selected") is True
            ),
            None,
        )
        if matched is None:
            return False, health
        health = {
            "status": matched.get("status"),
            "provider_id": provider_id,
            "read_only": matched.get("read_only") is True,
            "heartbeat_verified": matched.get("status") == "CONNECTED",
        }
        verified = (
            matched.get("status") == "CONNECTED"
            and matched.get("read_only") is True
            and matched.get("execution_authorized") is False
        )
        return verified, health
    except Exception:
        return False, {"status": "STATUS_ERROR", "provider_id": provider_id}


class StandaloneMarketAnalysisService:
    """Uses the existing analysis pipeline but never creates an execution path."""

    def __init__(
        self,
        *,
        provider: MarketDataProvider,
        source: str,
        intelligence: UnifiedIntelligence,
        decision_sink: Callable[..., bool | None] | None = None,
        signal_evidence_sink: Callable[..., dict[str, Any]] | None = None,
        signal_outcome_sink: Callable[..., list[dict[str, Any]]] | None = None,
        market_data_provenance: str | None = None,
        signal_source_id: str | None = None,
        market_snapshot_sink: Callable[..., dict[str, Any]] | None = None,
        news_context_provider: Callable[[str], dict[str, Any]] | None = None,
        calendar_context_provider: Callable[[str], dict[str, Any]] | None = None,
        provider_status_provider: Callable[[], dict[str, Any]] | None = None,
        provider_id: str | None = None,
    ) -> None:
        if provider is None:
            raise ValueError("market data provider is required")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("market data source is required")
        self.provider = provider
        self.source = source.strip()
        self.intelligence = intelligence
        if decision_sink is not None and not callable(decision_sink):
            raise ValueError("decision_sink must be callable")
        self.decision_sink = decision_sink
        if signal_evidence_sink is not None and not callable(signal_evidence_sink):
            raise ValueError("signal_evidence_sink must be callable")
        if signal_outcome_sink is not None and not callable(signal_outcome_sink):
            raise ValueError("signal_outcome_sink must be callable")
        if market_data_provenance not in (None, "REAL_MARKET_DATA"):
            raise ValueError("unsupported market data provenance")
        self.signal_evidence_sink = signal_evidence_sink
        self.signal_outcome_sink = signal_outcome_sink
        self.market_data_provenance = market_data_provenance
        if signal_source_id is not None and (not isinstance(signal_source_id, str) or not signal_source_id.strip()):
            raise ValueError("signal_source_id must be non-empty text")
        self.signal_source_id = signal_source_id.strip() if signal_source_id else self.source
        if market_snapshot_sink is not None and not callable(market_snapshot_sink):
            raise ValueError("market_snapshot_sink must be callable")
        self.market_snapshot_sink = market_snapshot_sink
        if news_context_provider is not None and not callable(news_context_provider):
            raise ValueError("news_context_provider must be callable")
        self.news_context_provider = news_context_provider
        if calendar_context_provider is not None and not callable(calendar_context_provider):
            raise ValueError("calendar_context_provider must be callable")
        self.calendar_context_provider = calendar_context_provider
        if provider_status_provider is not None and not callable(provider_status_provider):
            raise ValueError("provider_status_provider must be callable")
        self.provider_status_provider = provider_status_provider
        self.provider_id = provider_id.strip() if isinstance(provider_id, str) and provider_id.strip() else None
        self.feed = MarketDataFeed(provider, source=self.source)
        self.orchestrator = TradingOrchestrator(
            feed=self.feed,
            pipeline=StrategyPipeline(),
            decision_engine=DecisionEngine(RiskManager()),
            quality_evaluator=SignalQualityEvaluator(),
            senior_context_builder=self._build_senior_context,
        )

    def _decision_record_id(self, symbol: str, timeframe: str, candle_at: str) -> str:
        # Source/account identity belongs in the deduplication key: two
        # different broker accounts can legitimately analyze the same candle.
        identity = f"{self.source}|{symbol}|{timeframe}|{candle_at}"
        return "market-" + sha256(identity.encode("utf-8")).hexdigest()[:32]

    def _build_senior_context(self, candles, operational_state):
        if len(candles) < 3:
            return None
        request = SeniorContextInput(
            context_id=f"standalone:{candles[-1].timestamp.isoformat()}",
            candles=tuple(candles),
            available_nodes=("market_data", "price_history", "temporal_context"),
            observed_nodes=("market_data", "price_history", "temporal_context"),
            gaps={},
            relationships_reviewed=(
                "market_data-price_history",
                "price_history-temporal_context",
            ),
            risk_observations=(
                RiskObservation(
                    RiskDomain.DATA_QUALITY,
                    f"{len(candles)} candles normalizados e recebidos pelo provider {self.source}.",
                    True,
                    ("market_data_feed", "candle_validator"),
                ),
            ),
            available_risk_domains=(RiskDomain.DATA_QUALITY,),
        )
        return self.intelligence.assess_market(request)

    def analyze(
        self,
        *,
        symbol: str,
        timeframe: str,
        limit: int = 120,
        confirmed: bool = False,
        filters_ok: bool = False,
        decision_context: TenantContext | None = None,
        live_candle: Candle | None = None,
    ) -> dict[str, Any]:
        if not isinstance(confirmed, bool) or not isinstance(filters_ok, bool):
            raise ValueError("confirmed and filters_ok must be booleans")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol is required")
        timeframe = normalize_timeframe(timeframe)
        # D1/W1 session boundaries are broker-specific. This standalone service
        # does not receive the monitor's verified session-calendar decision or
        # the next session boundary, so it must not publish a timed signal or
        # persist evidence/outcomes using a guessed 24h/7d interval.
        session_calendar_available = not timeframe.endswith(("d", "w"))
        if isinstance(limit, bool) or not isinstance(limit, int) or not 3 <= limit <= 1000:
            raise ValueError("limit must be an integer from 3 to 1000")
        request = MarketDataRequest(symbol=symbol, timeframe=timeframe, limit=limit)
        result = self.orchestrator.evaluate(
            request,
            operational_state=None,
            market_context=None,
            confirmed=confirmed,
            filters_ok=filters_ok,
            filters_required=True,
            live_candle=live_candle,
        )
        interval = int(get_timeframe_interval(timeframe).total_seconds())
        # A closed candle may back a signal only until the next candle cycle closes.
        # MarketDataRuntimeIntegrity compares against the expected close boundary
        # (now - interval), so interval - 1 seconds expires it at the next boundary.
        max_age = max(1, interval - 1)
        integrity = MarketDataRuntimeIntegrity(
            integrity=MarketDataIntegrity(max_age_seconds=max_age)
        ).assess(
            BrokerMarketDataSnapshot(
                symbol=symbol,
                timeframe=timeframe,
                candles=result.market_data.candles,
                source=result.market_data.source,
                received_at=result.market_data.received_at,
            ),
            now=datetime.now().astimezone(),
            expected_interval_seconds=interval,
        )
        news_context: dict[str, Any] = {
            "status": "NOT_CONFIGURED",
            "live": False,
            "records": [],
            "limitations": ["No trusted cached news context provider is attached."],
        }
        news_review_status = "NOT_CHECKED"
        if self.news_context_provider is not None:
            try:
                supplied_news = self.news_context_provider(symbol)
                if not isinstance(supplied_news, dict):
                    raise ValueError("news context provider returned an invalid payload")
                processing = supplied_news.get("evidence_processing", {})
                records = processing.get("records", []) if isinstance(processing, dict) else []
                if not isinstance(records, list):
                    records = []
                # Existing news evidence is headline/feed evidence only. A
                # record can block publication as an unverified report, but
                # this pipeline never upgrades it to a verified fact.
                news_review_status = "UNVERIFIED" if records else "NOT_CHECKED"
                news_context = {
                    "status": str(processing.get("status", "UNKNOWN")) if isinstance(processing, dict) else "UNKNOWN",
                    "live": supplied_news.get("live") is True,
                    "collection": supplied_news.get("collection"),
                    "records": [
                        {
                            key: record.get(key)
                            for key in (
                                "evidence_id", "source_id", "source_tier", "title",
                                "url", "published_at", "event_categories",
                                "affected_assets", "fact_status",
                                "corroboration_status", "limitations",
                            )
                        }
                        for record in records if isinstance(record, dict)
                    ],
                    "classified_items": supplied_news.get("classified_items", []),
                    "fact_confirmation": "NEVER_AUTOMATIC",
                    "limitations": [
                        "headline_and_feed_summary_evidence_only",
                        "cross_source_match_is_not_independent_fact_confirmation",
                        "no_sentiment_or_direction_inferred",
                        "absence_of_matching_headlines_is_not_proof_of_no_market_event",
                    ],
                }
            except Exception as exc:
                news_context = {
                    "status": "READ_ERROR",
                    "live": False,
                    "records": [],
                    "error_class": type(exc).__name__,
                    "limitations": ["News context read failed; no directional conclusion is allowed."],
                }
                news_review_status = "NOT_CHECKED"

        calendar_context: dict[str, Any] = {
            "status": "NOT_CONFIGURED",
            "live": False,
            "coverage_complete": False,
            "events": [],
            "limitations": ["No trusted cached economic-calendar provider is attached."],
        }
        calendar_review_status = "NOT_CHECKED"
        if self.calendar_context_provider is not None:
            try:
                supplied_calendar = self.calendar_context_provider(symbol)
                if not isinstance(supplied_calendar, dict):
                    raise ValueError("calendar context provider returned an invalid payload")
                events = supplied_calendar.get("events", [])
                if not isinstance(events, list):
                    events = []
                calendar_live = supplied_calendar.get("live") is True
                coverage_complete = supplied_calendar.get("coverage_complete") is True
                calendar_review_status = (
                    "UNVERIFIED" if events
                    else "NO_RELEVANT_EVENT" if calendar_live and coverage_complete
                    else "NOT_CHECKED"
                )
                calendar_context = {
                    "status": str(supplied_calendar.get("status", "UNKNOWN")),
                    "live": calendar_live,
                    "coverage_complete": coverage_complete,
                    "coverage_scope": supplied_calendar.get("coverage_scope"),
                    "events": events,
                    "worker": supplied_calendar.get("worker"),
                    "limitations": [
                        "only configured source adapters are covered",
                        "events require impact/risk review before directional publication",
                        "no market direction or probability inferred from calendar events",
                    ],
                }
            except Exception as exc:
                calendar_context = {
                    "status": "READ_ERROR",
                    "live": False,
                    "coverage_complete": False,
                    "events": [],
                    "error_class": type(exc).__name__,
                    "limitations": ["Calendar context read failed; no directional conclusion is allowed."],
                }
                calendar_review_status = "NOT_CHECKED"

        snapshot = BrokerMarketDataSnapshot(
            symbol=symbol,
            timeframe=timeframe,
            candles=tuple(result.market_data.candles),
            source=result.market_data.source,
            received_at=result.market_data.received_at,
        )
        snapshot_audit = {"status": "NOT_RECORDED", "reason": "TRUSTED_PROVIDER_CONTEXT_REQUIRED"}
        if (
            self.market_snapshot_sink is not None
            and self.market_data_provenance == "REAL_MARKET_DATA"
            and isinstance(decision_context, TenantContext)
        ):
            snapshot_material = "|".join((
                self.signal_source_id,
                symbol.strip().upper(),
                timeframe,
                snapshot.received_at.astimezone(timezone.utc).isoformat(),
                snapshot.candles[-1].timestamp.astimezone(timezone.utc).isoformat(),
                repr(tuple((
                    candle.timestamp.astimezone(timezone.utc).isoformat(),
                    float(candle.open), float(candle.high), float(candle.low),
                    float(candle.close), float(candle.volume),
                ) for candle in snapshot.candles)),
            ))
            snapshot_id = "market-snapshot-" + sha256(snapshot_material.encode("utf-8")).hexdigest()
            try:
                snapshot_audit = self.market_snapshot_sink(
                    snapshot, decision_context, snapshot_id, self.signal_source_id
                )
            except Exception as exc:
                snapshot_audit = {
                    "status": "PERSISTENCE_ERROR",
                    "error_class": type(exc).__name__,
                    "snapshot_id": snapshot_id,
                }

        # Real-market lineage is mandatory regardless of whether the caller
        # supplied an owner. Without authenticated tenant context the sink
        # cannot persist a correctly scoped snapshot, so publication must wait.
        snapshot_required = self.market_data_provenance == "REAL_MARKET_DATA"
        snapshot_lineage_ready = (
            not snapshot_required
            or (
                isinstance(snapshot_audit, dict)
                and snapshot_audit.get("status") in {"RECORDED", "ALREADY_RECORDED"}
            )
        )

        candidate_signal = result.analysis.signal.value
        senior = result.senior_context
        senior_complete = senior is not None and senior.quality.value == "COMPLETE"
        senior_posture = (
            senior.senior_assessment.posture.value
            if senior is not None else "INSUFFICIENT"
        )
        gated = (
            SeniorAnalysisGate().evaluate(
                analysis=result.analysis,
                senior_context=senior,
            )
            if senior is not None else None
        )
        senior_reassessment = senior_posture in {"REASSESS", "INSUFFICIENT"}
        safe = (
            session_calendar_available
            and integrity.safe_for_analysis
            and snapshot_lineage_ready
            and senior_complete
            and not senior_reassessment
            and gated is not None
            and gated.signal.value != "AGUARDAR"
        )
        signal = gated.signal.value if safe else "AGUARDAR"
        reason = gated.reason if gated is not None else result.analysis.reason
        if not session_calendar_available:
            reason = "Análise suspensa: calendário de sessão D1/W1 específico do provedor não foi validado neste serviço."
        elif not integrity.safe_for_analysis:
            reason = f"Análise suspensa: {integrity.message}."
        elif not snapshot_lineage_ready:
            reason = "Análise suspensa: snapshot imutável do provedor não foi confirmado; nenhuma recomendação direcional será publicada."
        elif not senior_complete or senior_reassessment:
            reason = "Análise suspensa: o raciocínio sênior identificou contexto incompleto ou uma condição que exige reavaliação."
        elif gated is not None and gated.signal.value == "AGUARDAR":
            reason = gated.reason

        # Preserve the six numeric components produced by the real strategy
        # pipeline. They are transparent model inputs, not independent proof,
        # price forecasts, or calibrated probabilities.
        component_scores = result.analysis.evidence_components or {}
        component_labels = {
            "trend": "tendência",
            "pressure": "pressão",
            "structure": "estrutura",
            "rejection": "rejeição",
            "volume": "volume",
            "confirmation": "confirmação",
        }
        evidence_for = []
        evidence_against = []
        if signal in {"COMPRA", "VENDA"}:
            for component, raw_value in sorted(component_scores.items()):
                value = float(raw_value)
                supports = value > 50 if signal == "COMPRA" else value < 50
                opposes = value < 50 if signal == "COMPRA" else value > 50
                statement = (
                    f"{component_labels.get(component, component)}: "
                    f"{value:.1f}/100 ({'viés comprador' if value > 50 else 'viés vendedor' if value < 50 else 'neutro'}); "
                    "componente do modelo técnico, não confirmação independente"
                )
                if supports:
                    evidence_for.append(statement)
                elif opposes:
                    evidence_against.append(statement)
        evidence_against.extend(
            f"Filtro técnico bloqueador: {item}"
            for item in result.analysis.filter_blockers
        )
        candidate_direction = candidate_signal if candidate_signal in {"COMPRA", "VENDA"} else None
        invalidation_lookback = min(10, len(result.market_data.candles))
        invalidation_candles = result.market_data.candles[-invalidation_lookback:]
        candidate_invalidation = None
        if candidate_direction == "COMPRA":
            extreme = min(invalidation_candles, key=lambda candle: candle.low)
            candidate_invalidation = {
                "direction": candidate_direction,
                "price_level": float(extreme.low),
                "reference_candle_at": extreme.timestamp.isoformat(),
                "method": f"LOWEST_LOW_OF_LAST_{invalidation_lookback}_CANDLES",
                "status": "UNVALIDATED_CANDIDATE_NOT_RISK_APPROVED",
            }
        elif candidate_direction == "VENDA":
            extreme = max(invalidation_candles, key=lambda candle: candle.high)
            candidate_invalidation = {
                "direction": candidate_direction,
                "price_level": float(extreme.high),
                "reference_candle_at": extreme.timestamp.isoformat(),
                "method": f"HIGHEST_HIGH_OF_LAST_{invalidation_lookback}_CANDLES",
                "status": "UNVALIDATED_CANDIDATE_NOT_RISK_APPROVED",
            }

        technical_component_evidence = {
            "strategy_version": "technical-pipeline-v1",
            "candidate_signal": candidate_signal,
            "final_signal": signal,
            "component_scores": {
                key: float(value) for key, value in component_scores.items()
            },
            "filter_blockers": list(result.analysis.filter_blockers),
            "evidence_for": evidence_for,
            "evidence_against": evidence_against,
            "interpretation": "MODEL_COMPONENTS_ONLY_NOT_INDEPENDENT_CONFIRMATION",
            "probability_of_profit": None,
            "candidate_invalidation": candidate_invalidation,
            "candidate_invalidation_lookback": invalidation_lookback,
        }

        # Advisory review only. A recent read-only provider heartbeat can be
        # verified here, but it does not prove candle closure, risk invalidation,
        # verified net costs or same-cycle news correlation. This review cannot
        # upgrade a signal or authorize execution.
        provider_verified, provider_health = _verified_provider_health(
            self.provider_status_provider, self.provider_id
        )

        candle_close_attestation = _closed_candle_attestation(
            result.market_data.candles,
            timeframe,
            result.market_data.received_at,
        )
        recommendation_evidence_review = assess_recommendation_evidence(
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "signal": signal,
                "candle_closed": candle_close_attestation["closed"],
                "candle_close_attestation": candle_close_attestation,
                "provider_id": self.signal_source_id or self.source,
                "provider_verified": provider_verified,
                "provider_health": provider_health,
                "market_data_integrity_safe": bool(integrity.safe_for_analysis and session_calendar_available),
                "market_received_at": result.market_data.received_at.isoformat(),
                "strategy_version": "technical-pipeline-v1",
                "evidence_for": evidence_for,
                "evidence_against": evidence_against,
                "risk_invalidation": None,
                "cost_status": "GROSS_ONLY",
                "news_status": news_review_status,
                "calendar_status": calendar_review_status,
            },
            max_market_age_seconds=max_age,
        )
        recommendation_evidence_review["technical_signal_preserved"] = signal
        recommendation_evidence_review["review_scope"] = "HARD_GATE_FOR_DIRECTIONAL_PUBLICATION"
        recommendation_evidence_review["evidence_independence"] = "MODEL_COMPONENTS_ONLY_NOT_INDEPENDENT"

        # A technical candidate is not a publishable recommendation. The
        # evidence gate is fail-closed: until provider trust, closed-candle
        # attestation, independently verified net costs, risk validation and
        # news/calendar review are connected, the public signal remains WAIT.
        technical_candidate_signal = signal
        if not recommendation_evidence_review["publishable_directional_recommendation"]:
            signal = "AGUARDAR"
            gate_reason = (
                "Recomendação retida pelo filtro de evidências: "
                + "; ".join(recommendation_evidence_review["blockers"])
            )
            # Do not overwrite an earlier hard-stop explanation (for example,
            # missing immutable snapshot lineage or stale market data). Keep
            # the first safety blocker visible and append the independent gate.
            if reason.startswith("Análise suspensa:"):
                reason = f"{reason} {gate_reason}"
            else:
                reason = gate_reason
        recommendation_evidence_review["technical_signal_preserved"] = technical_candidate_signal
        recommendation_evidence_review["published_signal"] = signal
        technical_component_evidence["final_signal"] = signal
        technical_component_evidence["technical_candidate_signal"] = technical_candidate_signal

        score = result.quality.score
        score_semantics = "força da evidência, não probabilidade de acerto"
        signal_visual = {
            "color": {
                "COMPRA": "GREEN",
                "VENDA": "RED",
                "AGUARDAR": "YELLOW",
            }[signal],
            "arrow": {
                "COMPRA": "UP",
                "VENDA": "DOWN",
                "AGUARDAR": "NONE",
            }[signal],
            "score_color": {
                "COMPRA": "GREEN",
                "VENDA": "RED",
                "AGUARDAR": "YELLOW",
            }[signal],
            # Probability is not calibrated yet; never color it as a
            # directional confidence cue based only on COMPRA/VENDA.
            "profit_probability_color": "NEUTRAL",
        }
        # Keep directional analysis separate from an executable trade plan.
        # This service has no independently verified executable quote, technical
        # stop/target approval, net trading costs, account/margin snapshot, or
        # portfolio open-risk snapshot. A candle extreme is only a candidate
        # invalidation reference and must never be promoted to an approved stop.
        trade_plan = {
            "status": "BLOCKED_INCOMPLETE_VALIDATION",
            "direction": signal,
            "entry_price": None,
            "stop_loss": None,
            "take_profit": None,
            "risk_amount": None,
            "risk_currency": None,
            "position_size": None,
            "estimated_profit": None,
            "risk_reward_ratio": None,
            "blockers": [
                "EXECUTABLE_ENTRY_PRICE_NOT_VERIFIED",
                "TECHNICAL_STOP_NOT_VALIDATED",
                "TAKE_PROFIT_NOT_VALIDATED",
                "NET_TRANSACTION_COSTS_NOT_VERIFIED",
                "ACCOUNT_AND_MARGIN_SNAPSHOT_NOT_AVAILABLE",
                "PORTFOLIO_OPEN_RISK_NOT_VERIFIED",
            ],
            "candidate_invalidation_is_not_an_approved_stop": True,
            "execution_authorized": False,
            "order_submitted": False,
        }
        signal_card = {
            "symbol": symbol,
            "direction": signal,
            "timeframe": timeframe,
            "cycle_candle_at": result.market_data.candles[-1].timestamp.isoformat(),
            "valid_until": (
                result.market_data.candles[-1].timestamp
                + get_timeframe_interval(timeframe) * 2
            ).isoformat() if session_calendar_available else None,
            "visual": signal_visual,
            "score": score,
            "score_type": "EVIDENCE_STRENGTH",
            "score_semantics": score_semantics,
            "display": f"{symbol} · {signal} · {score}/100",
            "state": "READY_FOR_MANUAL_REVIEW" if safe else "WAIT",
            "trade_plan": trade_plan,
            "recommendation_evidence_review": recommendation_evidence_review,
            "technical_component_evidence": technical_component_evidence,
            "news_context": news_context,
            "calendar_context": calendar_context,
            "probability_of_profit": None,
            "profit_estimate": {
                "status": "NOT_AVAILABLE",
                "value": None,
                "unit": "PRICE_OR_ACCOUNT_CURRENCY",
                "reason": "Sem preço executável, tamanho de posição, alvo, custos e modelo de saída validados; não inventar lucro estimado.",
            },
            "risk_estimate": {
                "status": "NOT_AVAILABLE",
                "value": None,
                "unit": "PRICE_OR_ACCOUNT_CURRENCY",
                "reason": "Sem preço executável, invalidação/stop, exposição e custos validados; não inventar risco estimado.",
            },
            "profit_probability": {
                "status": "NOT_CALIBRATED",
                "value": None,
                "unit": "PERCENT",
                "account_mode": None,
                "sample_count": 0,
                "calibration_required": True,
                "reason": "Estimativa indisponível até haver resultados representativos e validados para este contexto DEMO ou REAL.",
            },
            "entry_price": None,
            "stop_loss": None,
            "take_profit": None,
            "manual_entry_only": True,
            "execution_authorized": False,
            "order_submitted": False,
        }
        response = {
            "status": "ANALYZED" if safe else "REASSESS_REQUIRED",
            "symbol": symbol,
            "timeframe": timeframe,
            "signal": signal,
            "signal_cycle": {
                "candle_open_at": result.market_data.candles[-1].timestamp.isoformat(),
                "valid_until": (
                    result.market_data.candles[-1].timestamp
                    + get_timeframe_interval(timeframe) * 2
                ).isoformat() if session_calendar_available else None,
                "status": (
                    "VALID" if integrity.safe_for_analysis else "EXPIRED_OR_DATA_UNSAFE"
                ) if session_calendar_available else "SESSION_CALENDAR_UNAVAILABLE",
            },
            "candidate_signal": candidate_signal,
            "score": score,
            "score_semantics": score_semantics,
            "signal_card": signal_card,
            "trade_plan": trade_plan,
            "recommendation_evidence_review": recommendation_evidence_review,
            "technical_component_evidence": technical_component_evidence,
            "news_context": news_context,
            "calendar_context": calendar_context,
            "reason": reason,
            "confirmed": result.analysis.confirmed,
            "quality": {
                "score": result.quality.score,
                "level": result.quality.level.value,
                "actionable": False,
            },
            "market_data": {
                "source": result.market_data.source,
                "received_at": result.market_data.received_at.isoformat(),
                "last_candle_at": result.market_data.candles[-1].timestamp.isoformat(),
                "candle_count": len(result.market_data.candles),
                "ohlcv": [
                    {
                        "timestamp": candle.timestamp.isoformat(),
                        "open": candle.open,
                        "high": candle.high,
                        "low": candle.low,
                        "close": candle.close,
                        "volume": candle.volume,
                    }
                    for candle in result.market_data.candles[-120:]
                ],
            },
            "data_integrity": {
                **integrity.to_dict(),
                "safe_for_analysis": bool(integrity.safe_for_analysis and session_calendar_available),
                "session_calendar_status": (
                    "VERIFIED_NOT_REQUIRED" if session_calendar_available
                    else "SESSION_CALENDAR_UNAVAILABLE"
                ),
            },
            "senior_context": (
                {
                    "cycle_id": senior.cycle_id,
                    "quality": senior.quality.value,
                    "posture": senior_posture,
                    "unresolved_questions": list(senior.unresolved_questions),
                    "execution_authorized": False,
                }
                if senior is not None else {"status": "INSUFFICIENT"}
            ),
            "decision": "ANALYSIS_ONLY",
            "execution_allowed": False,
            "execution_authorized": False,
            "order_submitted": False,
        }
        response["market_snapshot_audit"] = snapshot_audit
        response["signal_outcome_audit"] = {"status": "NOT_CONFIGURED", "resolved_count": 0}
        if (
            self.signal_outcome_sink is not None
            and self.market_data_provenance == "REAL_MARKET_DATA"
            and isinstance(decision_context, TenantContext)
            and integrity.safe_for_analysis
            and session_calendar_available
            and snapshot_lineage_ready
        ):
            last_candle = result.market_data.candles[-1]
            outcome_candle = {
                "symbol": symbol,
                "timeframe": timeframe,
                "open_time": last_candle.timestamp.isoformat(),
                "open": last_candle.open,
                "high": last_candle.high,
                "low": last_candle.low,
                "close": last_candle.close,
            }
            try:
                resolved = self.signal_outcome_sink(
                    decision_context,
                    source_id=self.signal_source_id,
                    candle=outcome_candle,
                    provenance=self.market_data_provenance,
                )
                response["signal_outcome_audit"] = {
                    "status": "PROCESSED",
                    "resolved_count": len(resolved),
                    "outcomes": resolved,
                }
            except Exception as exc:
                response["signal_outcome_audit"] = {
                    "status": "PERSISTENCE_ERROR",
                    "resolved_count": 0,
                    "error_class": type(exc).__name__,
                }
        response["signal_evidence_audit"] = {"status": "NOT_CONFIGURED"}
        if (
            self.signal_evidence_sink is not None
            and self.market_data_provenance == "REAL_MARKET_DATA"
            and isinstance(decision_context, TenantContext)
            and integrity.safe_for_analysis
            and session_calendar_available
            and snapshot_lineage_ready
        ):
            last_candle = result.market_data.candles[-1]
            candle_at = last_candle.timestamp
            candle_close_at = candle_at + get_timeframe_interval(timeframe)
            observed_at = datetime.now(timezone.utc)
            valid_until = candle_at + get_timeframe_interval(timeframe) * 2
            evidence_identity = (
                f"{self.signal_source_id}|{symbol.strip().upper()}|{timeframe}|"
                f"{candle_at.isoformat()}"
            )
            signal_id = "signal-" + sha256(evidence_identity.encode("utf-8")).hexdigest()[:32]
            try:
                audited = self.signal_evidence_sink(
                    decision_context,
                    signal_id=signal_id,
                    symbol=symbol,
                    timeframe=timeframe,
                    direction=signal,
                    model_version="standalone-technical-v1",
                    evidence_score=float(score),
                    score_semantics="EVIDENCE_STRENGTH_NOT_WIN_PROBABILITY",
                    candle_close_at=candle_close_at.isoformat(),
                    observed_at=observed_at.isoformat(),
                    valid_until=valid_until.isoformat(),
                    provenance=self.market_data_provenance,
                    source_id=self.signal_source_id,
                )
                response["signal_evidence_audit"] = {
                    "status": "RECORDED",
                    "signal_id": signal_id,
                    "timeframe": timeframe,
                    "score_type": "EVIDENCE_STRENGTH",
                    "probability_of_profit": None,
                    "store_status": audited.get("audit_status", "RECORDED"),
                }
            except Exception as exc:
                response["signal_evidence_audit"] = {
                    "status": "PERSISTENCE_ERROR",
                    "error_class": type(exc).__name__,
                    "signal_id": signal_id,
                }
        response["decision_memory"] = {"status": "NOT_CONFIGURED"}
        if self.decision_sink is not None:
            candle_at = result.market_data.candles[-1].timestamp.isoformat()
            stable_id = self._decision_record_id(symbol, timeframe, candle_at)
            decision_record = DecisionRecord(
                decision_id=stable_id,
                created_at=candle_at,
                symbol=symbol,
                timeframe=timeframe,
                signal=signal,
                score=float(score),
                confirmed=bool(result.analysis.confirmed),
                reason=reason,
                execution_allowed=False,
            )
            try:
                stored = (
                    self.decision_sink(decision_record)
                    if decision_context is None
                    else self.decision_sink(decision_record, decision_context)
                )
                response["decision_memory"] = {
                    "status": "SAVED" if stored is not False else "ALREADY_RECORDED",
                    "decision_id": stable_id,
                    "scope": "TENANT_AND_SUBJECT",
                }
            except Exception as exc:
                response["decision_memory"] = {
                    "status": "PERSISTENCE_ERROR",
                    "error_class": type(exc).__name__,
                    "decision_id": stable_id,
                }
        return response
