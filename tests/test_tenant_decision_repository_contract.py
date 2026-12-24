from __future__ import annotations

import unittest

from analysis.decision_record import DecisionRecord
from storage.tenant_decision_repository import ProductionTenantDecisionRepository


class FakeTenantStore:
    """Small provider double that enforces the tenant key on every operation."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict] = {}

    def save(self, record: dict, *, tenant_id: str) -> None:
        self.rows[(tenant_id, record["decision_id"])] = dict(record)

    def load(self, record_id: str, *, tenant_id: str) -> dict | None:
        value = self.rows.get((tenant_id, record_id))
        return None if value is None else dict(value)

    def list(self, *, tenant_id: str, limit: int = 100) -> list[dict]:
        rows = [dict(value) for (owner, _), value in self.rows.items() if owner == tenant_id]
        return rows[:limit]


class TenantDecisionRepositoryContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeTenantStore()
        self.repository = ProductionTenantDecisionRepository(self.store)
        self.record = DecisionRecord(
            decision_id="decision-001",
            created_at="2026-12-23T12:00:00+00:00",
            symbol="EURUSD",
            timeframe="5m",
            signal="AGUARDAR",
            score=42.0,
            confirmed=False,
            reason="Contexto insuficiente.",
            execution_allowed=False,
        )

    def test_same_decision_id_is_isolated_between_tenants(self) -> None:
        tenant_a = self.record
        tenant_b = DecisionRecord(
            **{**self.record.to_dict(), "reason": "Registro privado da conta B."}
        )
        self.repository.save(tenant_a, tenant_id="tenant-a")
        self.repository.save(tenant_b, tenant_id="tenant-b")

        loaded_a = self.repository.load("decision-001", tenant_id="tenant-a")
        loaded_b = self.repository.load("decision-001", tenant_id="tenant-b")

        self.assertEqual(loaded_a.reason, "Contexto insuficiente.")
        self.assertEqual(loaded_b.reason, "Registro privado da conta B.")

    def test_missing_tenant_is_rejected_for_all_operations(self) -> None:
        with self.assertRaises(ValueError):
            self.repository.save(self.record, tenant_id=" ")
        with self.assertRaises(ValueError):
            self.repository.load("decision-001", tenant_id="")
        with self.assertRaises(ValueError):
            self.repository.list(tenant_id=" ")

    def test_list_returns_only_the_requested_tenant_records(self) -> None:
        self.repository.save(self.record, tenant_id="tenant-a")
        self.repository.save(
            DecisionRecord(**{**self.record.to_dict(), "decision_id": "decision-002"}),
            tenant_id="tenant-b",
        )

        records = self.repository.list(tenant_id="tenant-a")

        self.assertEqual([item.decision_id for item in records], ["decision-001"])

    def test_invalid_list_limits_are_rejected(self) -> None:
        for limit in (0, -1, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.repository.list(tenant_id="tenant-a", limit=limit)


if __name__ == "__main__":
    unittest.main()
