from __future__ import annotations

import time

import pytest

from integration.tenant_push_receipt_maintenance_worker import TenantPushReceiptMaintenanceWorker
from security.tenant_context import TenantContext


class _ReceiptService:
    def __init__(self):
        self.calls = []

    def prune_expired(self, context, *, retention_seconds, limit):
        self.calls.append((context, retention_seconds, limit))
        return 2


def test_maintenance_prunes_only_explicit_trusted_owner_contexts():
    service = _ReceiptService()
    alice = TenantContext("tenant-a", "alice")
    bob = TenantContext("tenant-b", "bob")
    worker = TenantPushReceiptMaintenanceWorker(
        service,
        lambda: [alice, alice, bob],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        interval_seconds=60,
    )

    result = worker.run_once()

    assert result == {"owners": 2, "removed": 4}
    assert [call[0] for call in service.calls] == [alice, bob]
    assert all(call[1:] == (30 * 86400, 500) for call in service.calls)


def test_maintenance_rejects_unverified_context_shapes_and_owner_overflow():
    service = _ReceiptService()
    worker = TenantPushReceiptMaintenanceWorker(
        service,
        lambda: [TenantContext("tenant-a", "alice"), object()],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        max_owners_per_cycle=1,
    )
    with pytest.raises(PermissionError, match="not authenticated"):
        worker.run_once()

    overflow = TenantPushReceiptMaintenanceWorker(
        service,
        lambda: [TenantContext("tenant-a", "alice"), TenantContext("tenant-b", "bob")],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        max_owners_per_cycle=1,
    )
    with pytest.raises(RuntimeError, match="cycle limit"):
        overflow.run_once()


def test_maintenance_worker_is_supervised_and_reports_failures():
    service = _ReceiptService()
    worker = TenantPushReceiptMaintenanceWorker(
        service,
        lambda: [TenantContext("tenant-a", "alice")],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        interval_seconds=60,
    )
    worker.start()
    deadline = time.monotonic() + 2
    while worker.status()["last_cycle_at"] is None and time.monotonic() < deadline:
        time.sleep(0.01)
    running = worker.status()
    worker.stop()
    stopped = worker.status()

    assert running["state"] == "RUNNING"
    assert running["receipts_removed"] == 2
    assert stopped["running"] is False


def test_maintenance_rejects_missing_trusted_context_provider():
    with pytest.raises(ValueError, match="trusted owner"):
        TenantPushReceiptMaintenanceWorker(_ReceiptService(), lambda: [], None)


def test_maintenance_rejects_context_not_approved_by_trusted_validator():
    service = _ReceiptService()
    worker = TenantPushReceiptMaintenanceWorker(
        service,
        lambda: [TenantContext("tenant-a", "alice")],
        lambda candidate: None,
    )
    with pytest.raises(PermissionError, match="not authenticated"):
        worker.run_once()
    assert service.calls == []

def test_maintenance_worker_can_run_in_foreground_and_stop_from_supervisor():
    service = _ReceiptService()
    worker = TenantPushReceiptMaintenanceWorker(
        service,
        lambda: [TenantContext("tenant-a", "alice")],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        interval_seconds=60,
    )
    import threading

    process_thread = threading.Thread(target=worker.run_forever, daemon=True)
    process_thread.start()
    deadline = time.monotonic() + 2
    while worker.status()["last_cycle_at"] is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.status()["running"] is True
    worker.stop(timeout=2)
    process_thread.join(timeout=2)
    assert not process_thread.is_alive()
    assert worker.status()["running"] is False



def test_foreground_worker_can_stop_itself_without_joining_its_own_thread():
    service = _ReceiptService()
    worker = None

    def trusted_contexts():
        worker.stop()
        return [TenantContext("tenant-a", "alice")]

    worker = TenantPushReceiptMaintenanceWorker(
        service,
        trusted_contexts,
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        interval_seconds=60,
    )

    worker.run_forever()

    assert worker.status()["running"] is False
    assert worker.status()["state"] == "STOPPED"
    assert len(service.calls) == 1

