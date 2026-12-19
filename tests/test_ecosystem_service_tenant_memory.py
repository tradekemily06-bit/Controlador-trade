from __future__ import annotations

import pytest

from analysis.decision_store import DecisionStore
from core.ecosystem_notifications import (
    EcosystemNotification,
    NotificationKind,
    NotificationSeverity,
)
from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from integration.ecosystem_service import EcosystemService
from integration.standalone_application_factory import build_standalone_application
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
    assert record.signal == "AGUARDAR"
    assert record.reason == "Filtros de segurança não aprovados."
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

def test_ecosystem_service_tenant_memory_isolated_across_tenants_and_survives_reopen(tmp_path):
    database = tmp_path / "tenant.sqlite3"
    storage = SQLiteTenantStorage(database)
    service = EcosystemService(
        tenant_decision_memory=TenantScopedDecisionMemory(storage)
    )
    tenant_a = TenantContext("tenant-a", "subject-a")
    tenant_b = TenantContext("tenant-b", "subject-a")

    record = service.analyze_for_tenant(
        {"score": 76, "confirmed": True, "filters_ok": True,
         "symbol": "EURUSD", "timeframe": "M1"},
        tenant_a,
    )

    assert service.tenant_memory_view(tenant_b) == []

    reopened = EcosystemService(
        tenant_decision_memory=TenantScopedDecisionMemory(
            SQLiteTenantStorage(database)
        )
    )
    restored = reopened.tenant_memory_view(tenant_a)
    assert len(restored) == 1
    assert restored[0]["decision_id"] == record.decision_id
    assert restored[0]["timeframe"] == "M1"
    assert reopened.tenant_memory_view(tenant_b) == []


def test_ecosystem_service_tenant_memory_rejects_invalid_manual_outcome(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    service = EcosystemService(tenant_decision_memory=memory)
    owner = TenantContext("tenant-a", "subject-a")
    record = service.analyze_for_tenant({"score": 80}, owner)

    with pytest.raises(ValueError):
        service.record_tenant_outcome(owner, record.decision_id, "PROFIT GUARANTEED")



def test_default_runtime_analysis_memory_statistics_and_outcomes_use_tenant_store(tmp_path):
    database = tmp_path / "tenant.sqlite3"
    context = TenantContext("local-single-user", "verified-local-subject")
    legacy = DecisionStore(str(tmp_path / "legacy-decision-memory.sqlite3"))
    service = EcosystemService(
        decision_store=legacy,
        tenant_decision_memory=TenantScopedDecisionMemory(SQLiteTenantStorage(database)),
        default_tenant_context=context,
    )

    record = service.analyze({
        "score": 82, "confirmed": True, "filters_ok": True,
        "symbol": "EURUSD", "timeframe": "M5",
    })
    assert service.memory_view()[0]["decision_id"] == record.decision_id
    assert service.statistics()["total"] == 1
    assert legacy.load() == []
    status = service.system_status()
    assert status["memory_persistence"] == "TENANT_SCOPED_SQLITE"
    assert status["components"]["memory_persistence"] == "TENANT_SCOPED_SQLITE"

    service.record_outcome(record.decision_id, "WIN")
    assert service.statistics()["wins"] == 1
    assert service.statistics()["win_rate"] == 100.0

    reopened = EcosystemService(
        decision_store=DecisionStore(str(tmp_path / "legacy-reopened.sqlite3")),
        tenant_decision_memory=TenantScopedDecisionMemory(SQLiteTenantStorage(database)),
        default_tenant_context=context,
    )
    assert reopened.memory_view()[0]["outcome"] == "WIN"
    assert reopened.statistics()["total"] == 1
    assert reopened.statistics()["wins"] == 1



def test_default_runtime_notifications_use_one_tenant_inbox_and_outbox(tmp_path):
    database = tmp_path / "tenant-notifications.sqlite3"
    storage = SQLiteTenantStorage(database)
    context = TenantContext("local-single-user", "verified-local-subject")
    state = TenantScopedEcosystemState(storage)
    dispatcher = TenantNotificationDispatcher(state)
    service = EcosystemService(
        tenant_decision_memory=TenantScopedDecisionMemory(storage),
        default_tenant_context=context,
        tenant_notification_dispatcher=dispatcher,
    )
    notification = EcosystemNotification(
        notification_id="news:evidence-123",
        kind=NotificationKind.MARKET,
        severity=NotificationSeverity.IMPORTANT,
        title="Notícia de alto impacto",
        message="Triagem automática; ainda não é fato verificado.",
        requires_attention=True,
    )

    service.publish_notification(notification)
    service.publish_notification(notification)

    persisted = state.load_notifications(context)
    assert len(persisted) == 1
    assert persisted[0]["notification_id"] == "news:evidence-123"
    assert sum(item["notification_id"] == "news:evidence-123" for item in service.notification_items(include_info=True)) == 1
    assert service.notification_summary()["persistence"] == "TENANT_SCOPED"
    assert service.notification_summary()["external_delivery"] == "TENANT_OUTBOX"
    assert service.system_status()["notification_persistence"] == "TENANT_SCOPED"

    reopened_storage = SQLiteTenantStorage(database)
    reopened_state = TenantScopedEcosystemState(reopened_storage)
    reopened = EcosystemService(
        tenant_decision_memory=TenantScopedDecisionMemory(reopened_storage),
        default_tenant_context=context,
        tenant_notification_dispatcher=TenantNotificationDispatcher(reopened_state),
    )
    assert sum(item["notification_id"] == "news:evidence-123" for item in reopened.notification_items(include_info=True)) == 1
    assert reopened.notification_items(include_info=True)[0]["notification_id"] == "news:evidence-123"



def test_study_reads_and_updates_only_trusted_tenant_decision_memory(tmp_path):
    context = TenantContext("tenant-a", "subject-a")
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "study.sqlite3"))
    service = EcosystemService(
        decision_store=DecisionStore(str(tmp_path / "legacy-study.sqlite3")),
        tenant_decision_memory=memory,
        default_tenant_context=context,
    )
    record = service.analyze({"score": 84, "symbol": "EURUSD", "timeframe": "M1"})
    app = build_standalone_application(
        ecosystem_service=service,
        strategy_trial_context=context,
    )
    architecture = app.architecture()
    assert architecture["all_area_handlers_registered"] is True
    assert len(architecture["area_handler_registration_status"]) == 7

    history = app.handle(
        area="study",
        task="decision_history",
        context={"operation": "decision_history"},
    )
    assert history["result"]["records"][0]["decision_id"] == record.decision_id
    assert history["result"]["statistics"]["total"] == 1

    memory_area = app.handle(
        area="memory",
        task="consultar memória",
        context={"operation": "history"},
    )
    assert memory_area["status"] == "HANDLER_REGISTERED"
    assert memory_area["result"]["scope"] == "TENANT_SCOPED"
    assert memory_area["result"]["records"][0]["decision_id"] == record.decision_id

    updated = app.handle(
        area="study",
        task="record_decision_outcome",
        context={
            "operation": "record_decision_outcome",
            "decision_id": record.decision_id,
            "outcome": "WIN",
            "tenant_context": TenantContext("tenant-b", "attacker"),
        },
    )
    assert updated["result"]["record"]["outcome"] == "WIN"
    assert service.tenant_memory_view(context)[0]["outcome"] == "WIN"



def test_assistant_receives_verified_runtime_tenant_context_not_request_identity():
    context = TenantContext("local-single-user", "configured-subject")

    class AssistantSpy:
        def ask(self, **kwargs):
            self.kwargs = kwargs
            return {
                "conversation_id": "conversation-1",
                "answer": "Contexto local validado.",
                "read_only": True,
                "execution_allowed": False,
            }

    assistant = AssistantSpy()
    service = EcosystemService()
    app = build_standalone_application(
        ecosystem_service=service,
        assistant=assistant,
        trusted_identity="configured-subject",
        trusted_tenant_context=context,
        fiscal_owner_id="single:server-derived-owner",
    )

    response = app.handle(
        area="ecosystem_assistant",
        task="Resuma minha situação atual.",
        context={"tenant_context": TenantContext("tenant-attacker", "attacker")},
    )

    assert response["result"]["answer"] == "Contexto local validado."
    assert assistant.kwargs["identity"] == context
    assert assistant.kwargs["fiscal_owner_id"] == "single:server-derived-owner"


def test_assistant_factory_rejects_context_not_bound_to_configured_local_identity():
    with pytest.raises(PermissionError, match="single-user identity"):
        build_standalone_application(
            ecosystem_service=EcosystemService(),
            trusted_identity="configured-subject",
            trusted_tenant_context=TenantContext("local-single-user", "different-subject"),
        )
