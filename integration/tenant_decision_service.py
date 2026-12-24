from __future__ import annotations

from typing import Any

from analysis.decision_record import DecisionRecord
from core.signal_engine import SignalEngine
from security.request_context import ProductionRequestContext
from storage.tenant_decision_repository import TenantDecisionRepository


class TenantDecisionService:
    """Tenant-isolated decision history; never keeps a process-global user memory."""

    def __init__(
        self,
        repository: TenantDecisionRepository,
        *,
        engine: SignalEngine | None = None,
    ) -> None:
        self.repository = repository
        self.engine = engine or SignalEngine()

    @staticmethod
    def _require_context(context: ProductionRequestContext) -> str:
        if not isinstance(context, ProductionRequestContext) or not context.is_valid():
            raise PermissionError("verified production subject and tenant are required")
        return context.tenant_id

    def analyze(
        self,
        payload: dict[str, Any],
        *,
        context: ProductionRequestContext,
    ) -> DecisionRecord:
        tenant_id = self._require_context(context)
        result = self.engine.evaluate(
            score=payload.get("score", 50),
            confirmed=payload.get("confirmed", False),
            filters_ok=payload.get("filters_ok", True),
            symbol=payload.get("symbol"),
            timeframe=payload.get("timeframe"),
        )
        record = DecisionRecord.from_analysis(result)
        self.repository.save(record, tenant_id=tenant_id)
        return record

    def record_outcome(
        self,
        decision_id: str,
        outcome: str,
        *,
        context: ProductionRequestContext,
    ) -> DecisionRecord:
        tenant_id = self._require_context(context)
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
        tenant_id = self._require_context(context)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit deve estar entre 1 e 500")
        return [
            item.to_dict()
            for item in self.repository.list(tenant_id=tenant_id, limit=limit)
        ][::-1]
