import threading

import pytest

from integration.tenant_push_delivery_receipts import TenantPushDeliveryReceiptService
from security.tenant_context import TenantContext


class DurableBackend:
    production_durable = True

    def __init__(self):
        self.rows = {}
        self.lock = threading.RLock()

    def get(self, context, key):
        with self.lock:
            value = self.rows.get((context.tenant_id, context.subject_id, key))
            return None if value is None else [dict(item) for item in value] if isinstance(value, list) else dict(value)

    def put(self, context, key, value):
        with self.lock:
            self.rows[(context.tenant_id, context.subject_id, key)] = (
                [dict(item) for item in value] if isinstance(value, list) else dict(value)
            )

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        with self.lock:
            owner_key = (context.tenant_id, context.subject_id, key)
            current = self.rows.get(owner_key, [])
            if any(existing.get(unique_field) == item.get(unique_field) for existing in current):
                return False
            if len(current) >= limit:
                raise ValueError("atomic receipt event list limit reached")
            self.rows[owner_key] = [*current, dict(item)]
            return True

    def delete(self, context, key):
        with self.lock:
            self.rows.pop((context.tenant_id, context.subject_id, key), None)

    def list_keys(self, context, prefix):
        with self.lock:
            return [
                key for tenant, subject, key in self.rows
                if tenant == context.tenant_id and subject == context.subject_id and key.startswith(prefix)
            ]


def test_receipt_token_is_scoped_and_acknowledgement_is_idempotent():
    backend = DurableBackend()
    service = TenantPushDeliveryReceiptService(
        backend, lambda: b"r" * 32, ttl_seconds=300
    )
    owner = TenantContext("tenant-a", "alice")
    token = service.prepare(owner, "event-1", "phone-1", now=100)
    assert "tenant-a" not in token and "alice" not in token

    assert service.mark_provider_accepted(owner, "event-1", "phone-1", now=101)
    first = service.acknowledge(token, now=102)
    second = service.acknowledge(token, now=103)
    repeated_after_expiry = service.acknowledge(token, now=500)

    assert first == {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": True}
    assert second == {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": False}
    assert repeated_after_expiry == {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": False}
    events = backend.get(owner, service._record_key("event-1", "phone-1"))
    provider_event = next(item for item in events if item["event_id"] == "provider-accepted")
    assert provider_event["provider_accepted_at"] == 101


def test_receipt_rejects_tampering_expiry_and_unprepared_device():
    backend = DurableBackend()
    service = TenantPushDeliveryReceiptService(backend, lambda: b"k" * 32, ttl_seconds=60)
    owner = TenantContext("tenant-a", "alice")
    token = service.prepare(owner, "event-2", "phone-2", now=100)

    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    with pytest.raises(PermissionError):
        service.acknowledge(tampered, now=101)
    with pytest.raises(PermissionError, match="expired"):
        service.acknowledge(token, now=160)

    other = TenantPushDeliveryReceiptService(backend, lambda: b"o" * 32, ttl_seconds=60)
    with pytest.raises(PermissionError):
        other.acknowledge(token, now=101)


def test_receipt_capability_cannot_be_replayed_for_another_owner_or_device():
    backend = DurableBackend()
    service = TenantPushDeliveryReceiptService(backend, lambda: b"k" * 32, ttl_seconds=300)
    owner = TenantContext("tenant-a", "alice")
    token = service.prepare(owner, "event-3", "phone-3", now=100)
    service.prepare(TenantContext("tenant-a", "bob"), "event-3", "phone-3", now=100)

    assert service.acknowledge(token, now=101)["acknowledged"] is True
    bob_events = backend.get(
        TenantContext("tenant-a", "bob"),
        service._record_key("event-3", "phone-3"),
    )
    assert [event["status"] for event in bob_events] == ["PENDING"]


def test_receipt_requires_durable_backend_and_256_bit_encryption_key():
    class LocalBackend(DurableBackend):
        production_durable = False

    with pytest.raises(RuntimeError, match="production-durable"):
        TenantPushDeliveryReceiptService(LocalBackend(), lambda: b"k" * 32)
    service = TenantPushDeliveryReceiptService(DurableBackend(), lambda: b"short")
    with pytest.raises(RuntimeError, match="256 secret-managed bits"):
        service.prepare(TenantContext("tenant-a", "alice"), "event-4", "phone-4")



def test_receipt_capability_is_stable_across_dispatch_retries():
    backend = DurableBackend()
    service = TenantPushDeliveryReceiptService(backend, lambda: b"k" * 32, ttl_seconds=300)
    owner = TenantContext("tenant-a", "alice")

    first = service.prepare(owner, "event-stable", "phone-1", created_at=100, now=101)
    retry = service.prepare(owner, "event-stable", "phone-1", created_at=100, now=150)

    assert first == retry



def test_prepare_refuses_to_issue_a_capability_for_an_expired_queued_notification():
    service = TenantPushDeliveryReceiptService(DurableBackend(), lambda: b"k" * 32, ttl_seconds=60)
    with pytest.raises(ValueError, match="expired before dispatch"):
        service.prepare(
            TenantContext("tenant-a", "alice"),
            "old-event",
            "phone-1",
            created_at=100,
            now=160,
        )



def test_concurrent_provider_acceptance_cannot_overwrite_device_acknowledgement():
    backend = DurableBackend()
    service = TenantPushDeliveryReceiptService(backend, lambda: b"k" * 32, ttl_seconds=300)
    owner = TenantContext("tenant-a", "alice")
    token = service.prepare(owner, "event-race", "phone-1", created_at=100, now=101)
    barrier = threading.Barrier(2)
    results = []

    def accept_provider():
        barrier.wait()
        results.append(service.mark_provider_accepted(owner, "event-race", "phone-1", now=102))

    def acknowledge_device():
        barrier.wait()
        results.append(service.acknowledge(token, now=102)["status"])

    first = threading.Thread(target=accept_provider)
    second = threading.Thread(target=acknowledge_device)
    first.start()
    second.start()
    first.join(timeout=2)
    second.join(timeout=2)

    events = backend.get(owner, service._record_key("event-race", "phone-1"))
    statuses = {event["status"] for event in events}
    assert "SERVICE_WORKER_ACKNOWLEDGED" in statuses
    assert len(events) <= 3
    assert first.is_alive() is False and second.is_alive() is False



def test_expired_receipt_cleanup_is_scoped_to_the_supplied_owner():
    backend = DurableBackend()
    service = TenantPushDeliveryReceiptService(backend, lambda: b"k" * 32, ttl_seconds=60)
    owner = TenantContext("tenant-a", "alice")
    other_owner = TenantContext("tenant-b", "bob")
    service.prepare(owner, "old-event", "phone-1", created_at=100, now=101)
    service.prepare(other_owner, "other-event", "phone-2", created_at=100, now=101)

    removed = service.prune_expired(owner, now=60 + 100 + 30 * 86400, retention_seconds=30 * 86400)

    assert removed == 1
    assert backend.list_keys(owner, "push-delivery-receipt:v1:") == []
    assert len(backend.list_keys(other_owner, "push-delivery-receipt:v1:")) == 1
