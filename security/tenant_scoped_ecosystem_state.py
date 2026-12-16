from __future__ import annotations

from typing import Any

from security.tenant_storage import TenantStorageBoundary
from security.tenant_context import TenantContext


class TenantScopedEcosystemState:
    """Tenant-scoped preferences and notifications.

    This service is intentionally separate from the legacy single-runtime
    EcosystemStateStore. It never imports or migrates legacy global records:
    assigning those records to a tenant requires a verified ownership process.
    The caller must supply TenantContext created by trusted auth middleware.
    """

    _PREFERENCES_KEY = "ecosystem:preferences"
    _NOTIFICATIONS_KEY = "ecosystem:notifications"

    def __init__(self, storage: TenantStorageBoundary) -> None:
        if not isinstance(storage, TenantStorageBoundary):
            raise TypeError("TenantStorageBoundary implementation is required")
        if not callable(getattr(storage, "append_idempotent_list_item", None)):
            raise TypeError("tenant storage must implement conflict-detecting idempotent append")
        self.storage = storage

    @staticmethod
    def _context(context: TenantContext | None) -> TenantContext:
        if not isinstance(context, TenantContext):
            raise PermissionError("trusted tenant context is required")
        return context

    def load_preferences(self, context: TenantContext) -> dict[str, Any] | None:
        value = self.storage.get(self._context(context), self._PREFERENCES_KEY)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("stored tenant preferences have an invalid shape")
        return value

    def save_preferences(self, context: TenantContext, preferences: dict[str, Any]) -> None:
        if not isinstance(preferences, dict):
            raise ValueError("preferences must be an object")
        self.storage.put(self._context(context), self._PREFERENCES_KEY, preferences)

    def load_notifications(self, context: TenantContext) -> list[dict[str, Any]]:
        value = self.storage.get(self._context(context), self._NOTIFICATIONS_KEY)
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
            raise ValueError("stored tenant notifications have an invalid shape")
        return value

    def save_notifications(
        self, context: TenantContext, notifications: list[dict[str, Any]]
    ) -> None:
        """Idempotently append a batch; never replace a concurrently updated inbox.

        The historical name is retained for compatibility, but this operation
        is intentionally append-only. Replacing a read snapshot with put()
        could erase notifications committed by another request or worker.
        """
        trusted = self._context(context)
        if not isinstance(notifications, list) or any(
            not isinstance(item, dict) for item in notifications
        ):
            raise ValueError("notifications must be a list of objects")

        # Validate the entire batch before the first write. A duplicate ID with
        # different payload must not leave a partially committed notification
        # batch when the storage adapter rejects the later append.
        batch_by_id: dict[str, dict[str, Any]] = {}
        for item in notifications:
            notification_id = item.get("notification_id")
            if not isinstance(notification_id, str) or not notification_id.strip():
                raise ValueError("every notification requires a non-empty notification_id")
            previous = batch_by_id.get(notification_id)
            if previous is not None and previous != item:
                raise ValueError("notification_id reused with different content in one batch")
            batch_by_id[notification_id] = item

        for item in notifications:
            self.storage.append_idempotent_list_item(
                trusted,
                self._NOTIFICATIONS_KEY,
                item,
                unique_field="notification_id",
                limit=2000,
            )

    def append_notification(
        self, context: TenantContext, notification: dict[str, Any], *, limit: int = 500
    ) -> bool:
        """Append to one explicitly addressed tenant inbox; never broadcast."""
        trusted = self._context(context)
        if not isinstance(notification, dict):
            raise ValueError("notification must be an object")
        notification_id = notification.get("notification_id")
        if not isinstance(notification_id, str) or not notification_id.strip():
            raise ValueError("notification_id is required")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise ValueError("limit must be an integer between 1 and 2000")
        return self.storage.append_idempotent_list_item(
            trusted,
            self._NOTIFICATIONS_KEY,
            notification,
            unique_field="notification_id",
            limit=limit,
        )

    def readiness(self) -> dict[str, object]:
        return {
            "status": "LOCAL_TENANT_SCOPED_STORAGE",
            "tenant_context_required": True,
            "legacy_data_migrated": False,
            "production_durable": self.storage.ready_for_production,
            "production_ready": False,
            "execution_authorized": False,
        }
