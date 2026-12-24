from __future__ import annotations

import unittest
from unittest.mock import patch

from core.models import AnalysisResult, Signal
from integration.tenant_configured_decision_service import TenantConfiguredDecisionService
from security.request_context import ProductionRequestContext


class FakeRepository:
    def __init__(self) -> None:
        self.rows = {}

    def save(self, record, *, tenant_id: str) -> None:
        self.rows[(tenant_id, record.decision_id)] = record

    def load(self, decision_id: str, *, tenant_id: str):
        return self.rows.get((tenant_id, decision_id))

    def list(self, *, tenant_id: str, limit: int = 100):
        return [r for (owner, _), r in self.rows.items() if owner == tenant_id][:limit]


class FakeEngine:
    def __init__(self):
        self.calls = []

    def evaluate(self, **kwargs):
        self.calls.append(dict(kwargs))
        return AnalysisResult(
            signal=Signal.COMPRA,
            score=80,
            reason="Candidato de teste.",
            confirmed=True,
            symbol=kwargs.get("symbol"),
            timeframe=kwargs.get("timeframe"),
        )


class FakeSeniorContext:
    def assess(self, value):
        return "senior-context"


class FakeRiskBridge:
    def evaluate(self, payload):
        return "risk-assessment"


class FakeSeniorGate:
    def __init__(self):
        self.called = False

    def evaluate(self, *, analysis, senior_context, operational_risk):
        self.called = True
        self.asserted_inputs = (analysis, senior_context, operational_risk)
        return AnalysisResult(
            signal=Signal.AGUARDAR,
            score=0,
            reason="Bloqueado pelo gate de segurança.",
            confirmed=False,
            symbol=analysis.symbol,
            timeframe=analysis.timeframe,
        )


class TenantConfiguredDecisionServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository = FakeRepository()
        self.gate = FakeSeniorGate()
        self.service = TenantConfiguredDecisionService(
            self.repository,
            engine=FakeEngine(),
            senior_context=FakeSeniorContext(),
            operational_risk_bridge=FakeRiskBridge(),
            senior_analysis_gate=self.gate,
        )
        self.context = ProductionRequestContext("subject-1", "tenant-1")

    def test_analysis_uses_existing_senior_and_risk_gates_before_persisting(self):
        with patch(
            "integration.tenant_configured_decision_service.SeniorAnalysisBoundary.build_input",
            return_value="validated-context-input",
        ):
            record = self.service.analyze(
                {"score": 80, "confirmed": True, "symbol": "EURUSD", "timeframe": "5m"},
                context=self.context,
            )

        self.assertTrue(self.gate.called)
        self.assertEqual(record.signal, Signal.AGUARDAR.value)
        self.assertIs(self.repository.load(record.decision_id, tenant_id="tenant-1"), record)
        self.assertIsNone(self.repository.load(record.decision_id, tenant_id="tenant-other"))

    def test_unverified_client_market_data_cannot_confirm_an_actionable_signal(self):
        engine = FakeEngine()
        service = TenantConfiguredDecisionService(
            self.repository,
            engine=engine,
            senior_context=FakeSeniorContext(),
            operational_risk_bridge=FakeRiskBridge(),
            senior_analysis_gate=self.gate,
        )
        with patch(
            "integration.tenant_configured_decision_service.SeniorAnalysisBoundary.build_input",
            return_value="validated-context-input",
        ):
            service.analyze(
                {
                    "score": 95,
                    "confirmed": True,
                    "filters_ok": True,
                    "symbol": "EURUSD",
                    "timeframe": "5m",
                },
                context=self.context,
            )

        self.assertFalse(engine.calls[0]["confirmed"])
        self.assertFalse(engine.calls[0]["filters_ok"])

    def test_invalid_senior_input_persists_safe_wait_record(self):
        with patch(
            "integration.tenant_configured_decision_service.SeniorAnalysisBoundary.build_input",
            side_effect=ValueError("contexto ausente"),
        ):
            record = self.service.analyze({"score": 70}, context=self.context)

        self.assertEqual(record.signal, Signal.AGUARDAR.value)
        self.assertFalse(record.confirmed)
        self.assertFalse(record.execution_allowed)
        self.assertFalse(self.gate.called)

    def test_invalid_score_is_normalized_in_safe_wait_record(self):
        with patch(
            "integration.tenant_configured_decision_service.SeniorAnalysisBoundary.build_input",
            side_effect=ValueError("contexto ausente"),
        ):
            for invalid_score in ("not-a-number", float("nan"), float("inf"), 101, True):
                record = self.service.analyze(
                    {"score": invalid_score},
                    context=self.context,
                )
                self.assertEqual(record.signal, Signal.AGUARDAR.value)
                self.assertEqual(record.score, 0.0)

    def test_outcome_cannot_cross_tenant_boundary(self):
        from analysis.decision_record import DecisionRecord
        seed = DecisionRecord(
            decision_id="private-decision",
            created_at="2026-12-23T00:00:00+00:00",
            symbol="EURUSD",
            timeframe="5m",
            signal="AGUARDAR",
            score=20,
            confirmed=False,
            reason="Privado.",
        )
        self.repository.save(seed, tenant_id="tenant-1")
        other = ProductionRequestContext("subject-2", "tenant-2")
        with self.assertRaises(ValueError):
            self.service.record_outcome("private-decision", "WIN", context=other)

    def test_missing_verified_context_is_rejected(self):
        with self.assertRaises(PermissionError):
            self.service.memory_view(context=None)


if __name__ == "__main__":
    unittest.main()
