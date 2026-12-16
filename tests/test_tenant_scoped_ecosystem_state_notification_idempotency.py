from __future__ import annotations

import pytest

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState


def test_notification_retry_is_idempotent_but_changed_payload_is_rejected(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite")
    state = TenantScopedEcosystemState(storage)
    owner = TenantContext("tenant-a", "subject-a")
    notification = {
        "notification_id": "notice-1",
        "title": "Risk review",
        "message": "Review required",
    }

    assert state.append_notification(owner, notification) is True
    assert state.append_notification(owner, notification) is False
    with pytest.raises(
        ValueError, match="event_id already exists with different content"
    ):
        state.append_notification(
            owner,
            {**notification, "message": "Changed after publication"},
        )

    assert state.load_notifications(owner) == [notification]


def test_notification_ids_are_isolated_by_subject(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite")
    state = TenantScopedEcosystemState(storage)
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-a", "subject-b")
    notification = {
        "notification_id": "notice-shared-id",
        "title": "Private",
        "message": "Only for subject A",
    }

    assert state.append_notification(owner_a, notification) is True
    assert state.load_notifications(owner_b) == []
    assert state.append_notification(
        owner_b, {**notification, "message": "Only for subject B"}
    ) is True


def test_save_notifications_uses_conflict_detecting_idempotency(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite")
    state = TenantScopedEcosystemState(storage)
    owner = TenantContext("tenant-a", "subject-a")
    notification = {
        "notification_id": "notice-batch-1",
        "title": "Update",
        "message": "New information",
    }

    state.save_notifications(owner, [notification])
    state.save_notifications(owner, [notification])
    with pytest.raises(
        ValueError, match="event_id already exists with different content"
    ):
        state.save_notifications(
            owner, [{**notification, "message": "Conflicting content"}]
        )
    assert state.load_notifications(owner) == [notification]


def test_conflicting_ids_inside_batch_are_rejected_before_any_write(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite")
    state = TenantScopedEcosystemState(storage)
    owner = TenantContext("tenant-a", "subject-a")
    first = {
        "notification_id": "duplicate-in-batch",
        "title": "First version",
        "message": "Original",
    }
    conflicting = {
        "notification_id": "duplicate-in-batch",
        "title": "Changed version",
        "message": "Conflicting payload",
    }

    with pytest.raises(
        ValueError, match="notification_id reused with different content in one batch"
    ):
        state.save_notifications(owner, [first, conflicting])

    assert state.load_notifications(owner) == []
