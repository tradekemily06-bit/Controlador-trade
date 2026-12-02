from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable

from integration.pywebpush_sender import PyWebPushSender
from integration.tenant_web_push_notification_sink import TenantWebPushNotificationSink
from integration.tenant_push_delivery_receipts import TenantPushDeliveryReceiptService
from security.encrypted_push_subscription_store import (
    AtomicDurableTenantRecordBackend,
    EncryptedTenantPushSubscriptionStore,
)
from security.push_subscription_registry import TenantPushSubscriptionRegistry


@dataclass(frozen=True)
class TenantWebPushComponents:
    """Matched registration and delivery components sharing one encrypted store."""

    subscription_registry: TenantPushSubscriptionRegistry
    notification_sink: TenantWebPushNotificationSink
    public_key_provider: Callable[[], str]
    receipt_service: TenantPushDeliveryReceiptService


def build_tenant_web_push_components(
    backend: AtomicDurableTenantRecordBackend,
    *,
    encryption_key_provider: Callable[[], bytes],
    vapid_private_key_provider: Callable[[], str],
    vapid_public_key_provider: Callable[[], str],
    vapid_subject: str,
    receipt_encryption_key_provider: Callable[[], bytes],
    ttl_seconds: int = 300,
    timeout_seconds: float = 10.0,
) -> TenantWebPushComponents:
    """Build secure subscription registration and outbox delivery components.

    The caller must supply a durable owner-scoped backend and host-managed
    encryption, VAPID and receipt-encryption keys. The receipt encryption key must
    remain verifiable for the full receipt TTL. This factory never reads
    secrets from environment variables or starts workers. The host must mount
    TenantPushSubscriptionWSGI with the returned registry, receipt_service,
    public_key_provider and its exact HTTPS frontend origin.
    """
    # Fail during composition rather than after the first user attempts to
    # subscribe. The key remains supplied by the host secret manager and is
    # never retained by this factory.
    if not callable(vapid_public_key_provider):
        raise RuntimeError("VAPID public key must come from the host secret/configuration manager")
    public_key = vapid_public_key_provider()
    if not isinstance(public_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{80,100}", public_key):
        raise RuntimeError("VAPID public key is invalid")
    encryption_key = encryption_key_provider()
    if not isinstance(encryption_key, bytes) or len(encryption_key) != 32:
        raise RuntimeError("push subscription encryption key must be 32 secret-managed bytes")
    if not callable(receipt_encryption_key_provider):
        raise RuntimeError("push receipt encryption key must come from the host secret manager")
    receipt_service = TenantPushDeliveryReceiptService(
        backend,
        receipt_encryption_key_provider,
    )
    store = EncryptedTenantPushSubscriptionStore(
        backend,
        encryption_key_provider,
    )
    registry = TenantPushSubscriptionRegistry(store)
    sender = PyWebPushSender(
        vapid_private_key_provider,
        subject=vapid_subject,
        timeout_seconds=timeout_seconds,
    )
    sink = TenantWebPushNotificationSink(
        store,
        sender,
        ttl_seconds=ttl_seconds,
        receipt_service=receipt_service,
    )
    return TenantWebPushComponents(
        subscription_registry=registry,
        notification_sink=sink,
        public_key_provider=vapid_public_key_provider,
        receipt_service=receipt_service,
    )
