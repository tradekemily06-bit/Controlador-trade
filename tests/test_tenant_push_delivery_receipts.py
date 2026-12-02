import pytest

from integration.tenant_push_delivery_receipts import TenantPushDeliveryReceiptService
from security.tenant_context import TenantContext


class DurableBackend:
    production_durable = True

    def __init__(self):
        self.rows = {}

    def get(self, context, key):
        return self.rows.get((context.tenant_id, context.subject_id, key))

    def put(self, context, key, value):
        self.rows[(context.tenant_id, context.subject_id, key)] = dict(value)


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
    assert backend.get(owner, service._record_key("event-1", "phone-1"))["provider_accepted_at"] == 101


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
    bob_record = backend.get(
        TenantContext("tenant-a", "bob"),
        service._record_key("event-3", "phone-3"),
    )
    assert bob_record["status"] == "PENDING"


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
