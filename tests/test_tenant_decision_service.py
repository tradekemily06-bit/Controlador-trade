from __future__ import annotations

import unittest

from analysis.decision_record import DecisionRecord
from security.request_context import ProductionRequestContext
from integration.tenant_decision_service import TenantDecisionService


class FakeRepository:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], DecisionRecord] = {}

    def save(self, record: DecisionRecord, *, tenant_id: str) -> None:
        self.rows[(tenant_id, record.decision_id)] = record

    def load(self, decision_id: str, *, tenant_id: str) -> DecisionRecord | None:
        return self.rows.get((tenant_id, decision_id))

    def list(self, *, tenant_id: str, limit: int = 100) -> list[DecisionRecord]:
        return [
            record for (owner, _), record in self.rows.items()
            if owner == tenant_id
        ][:limit]


class FixedEngine:
    def evaluate(self, **kwargs):
        from core.models import AnalysisResult, Signal
        return AnalysisResult(
            signal=Signal.AGUARDAR,
            score=float(kwargs["score"]),
            reason="Teste de isolamento.",
            confirmed=bool(kwargs["confirmed"]),
            symbol=kwargs.get("symbol"),
            timeframe=kwargs.get("timeframe"),
        )


class TenantDecisionServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = FakeRepository()
        self.service = TenantDecisionService(self.repository, engine=FixedEngine())
        self.tenant_a = ProductionRequestContext("subject-a", "tenant-a")
        self.tenant_b = ProductionRequestContext("subject-b", "tenant-b")

    def test_analyze_persists_only_under_verified_context_tenant(self) -> None:
        record = self.service.analyze(
            {"score": 30, "confirmed": False, "symbol": "EURUSD", "timeframe": "5m"},
            context=self.tenant_a,
        )

        self.assertIsNotNone(self.repository.load(record.decision_id, tenant_id="tenant-a"))
        self.assertIsNone(self.repository.load(record.decision_id, tenant_id="tenant-b"))

    def test_outcome_cannot_be_written_through_another_tenant(self) -> None:
        record = self.service.analyze(
            {"score": 30, "confirmed": False},
            context=self.tenant_a,
        )

        with self.assertRaises(ValueError):
            self.service.record_outcome(record.decision_id, "WIN", context=self.tenant_b)

    def test_memory_view_is_tenant_scoped(self) -> None:
        self.service.analyze({"score": 30}, context=self.tenant_a)
        self.service.analyze({"score": 40}, context=self.tenant_b)

        self.assertEqual(len(self.service.memory_view(context=self.tenant_a)), 1)
        self.assertEqual(len(self.service.memory_view(context=self.tenant_b)), 1)

    def test_missing_or_invalid_context_is_rejected(self) -> None:
        with self.assertRaises(PermissionError):
            self.service.memory_view(context=None)
        with self.assertRaises(PermissionError):
            self.service.memory_view(
                context=ProductionRequestContext("", "tenant-a")
            )


if __name__ == "__main__":
    unittest.main()
