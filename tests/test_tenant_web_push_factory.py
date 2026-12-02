import pytest

from integration.tenant_web_push_factory import build_tenant_web_push_components
from integration.tenant_web_push_notification_sink import TenantWebPushNotificationSink
from security.push_subscription_registry import TenantPushSubscriptionRegistry


class DurableBackend:
    production_durable = True

    def __init__(self):
        self.rows = {}

    def get(self, context, key):
        return self.rows.get((context.tenant_id, context.subject_id, key))

    def put(self, context, key, value):
        self.rows[(context.tenant_id, context.subject_id, key)] = value

    def delete(self, context, key):
        self.rows.pop((context.tenant_id, context.subject_id, key), None)

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        owner_key = (context.tenant_id, context.subject_id, key)
        current = self.rows.get(owner_key, [])
        if any(existing.get(unique_field) == item.get(unique_field) for existing in current):
            return False
        if len(current) >= limit:
            raise ValueError("atomic list limit reached")
        self.rows[owner_key] = [*current, dict(item)]
        return True

    def list_keys(self, context, prefix):
        return [
            key for tenant, subject, key in self.rows
            if tenant == context.tenant_id and subject == context.subject_id and key.startswith(prefix)
        ]


class LocalBackend(DurableBackend):
    production_durable = False


def test_factory_shares_encrypted_store_between_registry_and_sink():
    components = build_tenant_web_push_components(
        DurableBackend(),
        encryption_key_provider=lambda: b"k" * 32,
        vapid_private_key_provider=lambda: "A" * 48,
        vapid_public_key_provider=lambda: "B" * 87,
        vapid_subject="mailto:ops@example.com",
        receipt_encryption_key_provider=lambda: b"r" * 32,
    )
    assert isinstance(components.subscription_registry, TenantPushSubscriptionRegistry)
    assert isinstance(components.notification_sink, TenantWebPushNotificationSink)
    assert components.subscription_registry.store is components.notification_sink.store
    assert components.public_key_provider() == "B" * 87
    assert components.receipt_service is not None


def test_factory_fails_closed_for_local_backend_and_missing_secrets():
    with pytest.raises(RuntimeError, match="production-durable"):
        build_tenant_web_push_components(
            LocalBackend(),
            encryption_key_provider=lambda: b"k" * 32,
            vapid_private_key_provider=lambda: "A" * 48,
            vapid_public_key_provider=lambda: "B" * 87,
            vapid_subject="mailto:ops@example.com",
            receipt_encryption_key_provider=lambda: b"r" * 32,
        )

    with pytest.raises(RuntimeError, match="32 secret-managed bytes"):
        build_tenant_web_push_components(
            DurableBackend(),
            encryption_key_provider=lambda: b"short",
            vapid_private_key_provider=lambda: "A" * 48,
            vapid_public_key_provider=lambda: "B" * 87,
            vapid_subject="mailto:ops@example.com",
            receipt_encryption_key_provider=lambda: b"r" * 32,
        )


def test_factory_rejects_missing_or_malformed_public_vapid_key():
    for provider in (None, lambda: "not-a-vapid-key"):
        with pytest.raises(RuntimeError, match="VAPID public key"):
            build_tenant_web_push_components(
                DurableBackend(),
                encryption_key_provider=lambda: b"k" * 32,
                vapid_private_key_provider=lambda: "A" * 48,
                vapid_public_key_provider=provider,
                vapid_subject="mailto:ops@example.com",
                receipt_encryption_key_provider=lambda: b"r" * 32,
            )
