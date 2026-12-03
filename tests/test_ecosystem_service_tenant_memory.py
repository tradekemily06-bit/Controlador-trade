from __future__ import annotations

import pytest

from integration.ecosystem_service import EcosystemService
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_decision_memory import TenantScopedDecisionMemory


def test_ecosystem_service_tenant_analysis_and_outcome_are_context_scoped(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    service = EcosystemService(tenant_decision_memory=memory)
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-a", "subject-b")

    record = service.analyze_for_tenant(
        {
            "score": 88,
            "confirmed": True,
            "filters_ok": True,
            "symbol": "EURUSD",
            "timeframe": "M5",
        },
        owner_a,
    )

    assert record.execution_allowed is False
    assert [item["decision_id"] for item in service.tenant_memory_view(owner_a)] == [
        record.decision_id
    ]
    assert service.tenant_memory_view(owner_b) == []
    assert service.memory_view() == []

    updated = service.record_tenant_outcome(owner_a, record.decision_id, "WIN")
    assert updated.outcome == "WIN"
    assert service.tenant_memory_view(owner_a)[0]["outcome"] == "WIN"
    assert service.tenant_memory_view(owner_b) == []


def test_ecosystem_service_tenant_memory_requires_explicit_context(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    service = EcosystemService(tenant_decision_memory=memory)

    with pytest.raises(PermissionError, match="trusted tenant context"):
        service.tenant_memory_view(None)
    with pytest.raises(PermissionError, match="trusted tenant context"):
        service.analyze_for_tenant({"score": 50}, None)


def test_ecosystem_service_tenant_memory_requires_tenant_store(tmp_path):
    service = EcosystemService()

    with pytest.raises(RuntimeError, match="not configured"):
        service.analyze_for_tenant(
            {"score": 50}, TenantContext("tenant-a", "subject-a")
        )
