from __future__ import annotations

import pytest

from integration.ecosystem_service import EcosystemService
from integration.rss_news_provider import UnconfiguredNewsProvider
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_decision_memory import TenantScopedDecisionMemory


def _service(storage, context):
    return EcosystemService(
        tenant_decision_memory=TenantScopedDecisionMemory(storage),
        tenant_context=context,
        news_provider=UnconfiguredNewsProvider(),
    )


def test_ecosystem_service_persists_decisions_only_in_tenant_memory(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    service = _service(storage, owner)

    record = service.analyze({
        "score": 82,
        "confirmed": True,
        "filters_ok": True,
        "symbol": "EURUSD",
        "timeframe": "M5",
    })

    assert service.store is None
    assert [item.decision_id for item in service.memory] == [record.decision_id]
    restored = _service(storage, owner)
    assert [item.decision_id for item in restored.memory] == [record.decision_id]


def test_ecosystem_service_decision_memory_isolated_between_subjects(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-a", "subject-b")

    record = _service(storage, owner_a).analyze({"score": 75, "confirmed": True})
    other = _service(storage, owner_b)

    assert other.memory == []
    assert record.decision_id not in {item.decision_id for item in other.memory}


def test_ecosystem_service_persists_manual_outcome_before_updating_view(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    service = _service(storage, owner)
    record = service.analyze({"score": 80, "confirmed": True})

    updated = service.record_outcome(record.decision_id, "WIN")
    restored = _service(storage, owner)

    assert updated.outcome == "WIN"
    assert restored.memory[0].outcome == "WIN"
    assert restored.memory[0].execution_allowed is False


def test_ecosystem_service_rejects_missing_or_mixed_tenant_memory_context(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)

    with pytest.raises(PermissionError, match="requires trusted tenant context"):
        EcosystemService(
            tenant_decision_memory=memory,
            news_provider=UnconfiguredNewsProvider(),
        )


def test_tenant_local_memory_is_reported_as_warning_not_critical():
    from core.ecosystem_health import build_health_alerts

    alerts = build_health_alerts({
        "memory_persistence": "TENANT_SCOPED_LOCAL",
        "learning_persistence": "TENANT_SCOPED_LOCAL",
    })

    assert all(alert.severity == "WARNING" for alert in alerts)


def test_ecosystem_notifications_enter_tenant_outbox_once(tmp_path):
    from core.ecosystem_notifications import (
        EcosystemNotification,
        NotificationKind,
        NotificationSeverity,
    )
    from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
    from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState

    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    dispatcher = TenantNotificationDispatcher(TenantScopedEcosystemState(storage))
    service = EcosystemService(
        tenant_context=owner,
        tenant_notification_dispatcher=dispatcher,
        news_provider=UnconfiguredNewsProvider(),
    )
    notification = EcosystemNotification(
        notification_id="event-001",
        kind=NotificationKind.MARKET,
        severity=NotificationSeverity.IMPORTANT,
        title="Market event",
        message="Read-only event",
        requires_attention=True,
    )

    service.publish_notification(notification)

    assert dispatcher.outbox.status_counts(owner)["PENDING"] == 1
    assert dispatcher.outbox.status_counts(
        TenantContext("tenant-b", "subject-a")
    )["PENDING"] == 0
    assert [
        item["notification_id"]
        for item in dispatcher.state.load_notifications(owner)
    ] == ["event-001"]


def test_ecosystem_service_restores_notifications_from_tenant_inbox(tmp_path):
    from core.ecosystem_notifications import (
        EcosystemNotification,
        NotificationKind,
        NotificationSeverity,
    )
    from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
    from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState

    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    dispatcher = TenantNotificationDispatcher(TenantScopedEcosystemState(storage))
    first = EcosystemService(
        tenant_context=owner,
        tenant_notification_dispatcher=dispatcher,
        news_provider=UnconfiguredNewsProvider(),
    )
    first.publish_notification(EcosystemNotification(
        notification_id="restart-event",
        kind=NotificationKind.MARKET,
        severity=NotificationSeverity.INFO,
        title="Restart test",
        message="Persisted inbox event",
    ))

    restored = EcosystemService(
        tenant_context=owner,
        tenant_notification_dispatcher=dispatcher,
        news_provider=UnconfiguredNewsProvider(),
    )

    assert [item.notification_id for item in restored.notifications.all()] == ["restart-event"]


def test_local_single_user_legacy_notifications_remain_read_only_visible(tmp_path):
    from core.ecosystem_state_store import EcosystemStateStore
    from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
    from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState

    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    legacy = EcosystemStateStore(tmp_path / "legacy-ecosystem.sqlite3")
    legacy.save_notifications([{
        "notification_id": "legacy-notification",
        "kind": "MARKET",
        "severity": "INFO",
        "title": "Legacy notification",
        "message": "Kept as read-only history",
    }])
    owner = TenantContext("local-single-user", "subject-a")
    dispatcher = TenantNotificationDispatcher(TenantScopedEcosystemState(storage))

    service = EcosystemService(
        notification_state_store=legacy,
        tenant_context=owner,
        tenant_notification_dispatcher=dispatcher,
        news_provider=UnconfiguredNewsProvider(),
    )

    assert [item.notification_id for item in service.notifications.all()] == [
        "legacy-notification"
    ]
    assert legacy.load_notifications()[0]["notification_id"] == "legacy-notification"


def test_legacy_notifications_are_not_imported_into_other_tenant(tmp_path):
    from core.ecosystem_state_store import EcosystemStateStore
    from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
    from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState

    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    legacy = EcosystemStateStore(tmp_path / "legacy-ecosystem.sqlite3")
    legacy.save_notifications([{
        "notification_id": "legacy-private",
        "kind": "MARKET",
        "severity": "INFO",
        "title": "Legacy private",
        "message": "Must not cross tenant boundary",
    }])
    owner = TenantContext("tenant-b", "subject-b")
    dispatcher = TenantNotificationDispatcher(TenantScopedEcosystemState(storage))

    service = EcosystemService(
        notification_state_store=legacy,
        tenant_context=owner,
        tenant_notification_dispatcher=dispatcher,
        news_provider=UnconfiguredNewsProvider(),
    )

    assert service.notifications.all() == []
    assert legacy.load_notifications()[0]["notification_id"] == "legacy-private"
