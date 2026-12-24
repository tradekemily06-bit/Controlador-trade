from __future__ import annotations

from typing import Any
from math import isfinite

from analysis.decision_record import DecisionRecord
from core.senior_analysis_gate import SeniorAnalysisGate
from core.senior_context_orchestrator import SeniorContextOrchestrator
from core.signal_engine import SignalEngine
from integration.p137_operational_risk_bridge import OperationalRiskBridge
from integration.p135_senior_analysis_boundary import SeniorAnalysisBoundary
from security.request_context import ProductionRequestContext
from storage.tenant_decision_repository import TenantDecisionRepository


class TenantConfiguredDecisionService:
    """Production decision path with the same senior/risk gates and tenant storage.

    Unlike the local EcosystemService, this class never loads a process-global
    decision list. The verified request context is required for every operation.
    """

    def __init__(
        self,
        repository: TenantDecisionRepository,
        *,
        engine: SignalEngine,
        senior_context: SeniorContextOrchestrator,
        operational_risk_bridge: OperationalRiskBridge,
        senior_analysis_gate: SeniorAnalysisGate,
        market_data_verified: bool = False,
    ) -> None:
        self.repository = repository
        self.engine = engine
        self.senior_context = senior_context
        self.operational_risk_bridge = operational_risk_bridge
        self.senior_analysis_gate = senior_analysis_gate
        # Client-supplied candles/score are not an authenticated market-data feed.
        # Keep the signal non-actionable until a server-side provider verifies it.
        self.market_data_verified = bool(market_data_verified)

    @staticmethod
    def _tenant(context: ProductionRequestContext) -> str:
        if not isinstance(context, ProductionRequestContext) or not context.is_valid():
            raise PermissionError("verified production subject and tenant are required")
        return context.tenant_id

    def analyze(
        self,
        payload: dict[str, Any],
        *,
        context: ProductionRequestContext,
    ) -> DecisionRecord:
        tenant_id = self._tenant(context)
        try:
            context_input = SeniorAnalysisBoundary.build_input(payload)
        except ValueError as exc:
            from core.models import AnalysisResult, Signal

            raw_score = payload.get("score", 0)
            try:
                safe_score = float(raw_score) if not isinstance(raw_score, bool) else 0.0
            except (TypeError, ValueError, OverflowError):
                safe_score = 0.0
            if not isfinite(safe_score) or not 0 <= safe_score <= 100:
                safe_score = 0.0
            safe_result = AnalysisResult(
                signal=Signal.AGUARDAR,
                score=safe_score,
                reason=f"Análise sênior não pode ser concluída: {exc}.",
                confirmed=False,
                symbol=payload.get("symbol"),
                timeframe=payload.get("timeframe"),
            )
            record = DecisionRecord.from_analysis(safe_result)
            self.repository.save(record, tenant_id=tenant_id)
            return record

        senior = self.senior_context.assess(context_input)
        candidate = self.engine.evaluate(
            score=payload.get("score", 50),
            confirmed=bool(payload.get("confirmed", False)) and self.market_data_verified,
            filters_ok=bool(payload.get("filters_ok", True)) and self.market_data_verified,
            symbol=payload.get("symbol"),
            timeframe=payload.get("timeframe"),
        )
        operational_risk = self.operational_risk_bridge.evaluate(payload)
        gated = self.senior_analysis_gate.evaluate(
            analysis=candidate,
            senior_context=senior,
            operational_risk=operational_risk,
        )
        record = DecisionRecord.from_analysis(gated)
        self.repository.save(record, tenant_id=tenant_id)
        return record

    def record_outcome(
        self,
        decision_id: str,
        outcome: str,
        *,
        context: ProductionRequestContext,
    ) -> DecisionRecord:
        tenant_id = self._tenant(context)
        record = self.repository.load(decision_id, tenant_id=tenant_id)
        if record is None:
            raise ValueError("decision_id não encontrado neste tenant")
        updated = record.with_outcome(outcome, source="MANUAL_STUDY")
        self.repository.save(updated, tenant_id=tenant_id)
        return updated

    def memory_view(
        self,
        *,
        context: ProductionRequestContext,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        tenant_id = self._tenant(context)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit deve estar entre 1 e 500")
        return [
            record.to_dict()
            for record in self.repository.list(tenant_id=tenant_id, limit=limit)
        ][::-1]
