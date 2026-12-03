from __future__ import annotations

from types import SimpleNamespace
import threading
import time

import pytest

from integration.tenant_notification_owner_outbox_worker import TenantNotificationOwnerOutboxWorker
from security.postgres_tenant_context import BoundPostgresTenantAssertionConnectionFactory
from security.tenant_context import TenantContext


class _BaseFactory:
    shared_database = True
    production_durable = True

    def __call__(self):
        raise AssertionError("unit test must not open a database connection")


class _Signer:
    def issue(self, *, tenant_id, subject_id):
        return f"{tenant_id}.{subject_id}"


class _Sink:
    def deliver(self, idempotency_key, recipient, payload):
        pass


class _Outbox:
    def __init__(self, context):
        self.connection_factory = BoundPostgresTenantAssertionConnectionFactory(
            _BaseFactory(), _Signer(),
            tenant_id=context.tenant_id, subject_id=context.subject_id,
        )
        self.calls = []

    def dispatch_due(self, sink, *, limit, lease_seconds=60.0):
        self.calls.append((sink, limit, lease_seconds))
        return SimpleNamespace(claimed=1, provider_accepted=1, retried=0, dead_lettered=0)


def test_owner_worker_dispatches_each_verified_owner_with_matching_bound_outbox():
    alice = TenantContext("tenant-a", "alice")
    bob = TenantContext("tenant-b", "bob")
    outboxes = {}

    def factory(owner):
        outboxes[owner.key] = _Outbox(owner)
        return outboxes[owner.key]

    worker = TenantNotificationOwnerOutboxWorker(
        lambda: [alice, alice, bob],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        factory,
        _Sink(),
        batch_size=7,
    )

    result = worker.run_once()

    assert result == {
        "owners": 2, "claimed": 2, "provider_accepted": 2,
        "retried": 0, "dead_lettered": 0,
    }
    assert set(outboxes) == {alice.key, bob.key}
    assert all(outbox.calls[0][1:] == (7, 60.0) for outbox in outboxes.values())


def test_owner_worker_rejects_unverified_or_mismatched_owner_context():
    alice = TenantContext("tenant-a", "alice")
    bob = TenantContext("tenant-b", "bob")
    worker = TenantNotificationOwnerOutboxWorker(
        lambda: [alice],
        lambda candidate: candidate if isinstance(candidate, TenantContext) else None,
        lambda owner: _Outbox(bob),
        _Sink(),
    )
    with pytest.raises(PermissionError, match="does not match"):
        worker.run_once()

    denied = TenantNotificationOwnerOutboxWorker(
        lambda: [alice], lambda candidate: None, lambda owner: _Outbox(owner), _Sink()
    )
    with pytest.raises(PermissionError, match="not authenticated"):
        denied.run_once()


def test_owner_worker_rejects_non_bound_or_non_durable_outbox():
    alice = TenantContext("tenant-a", "alice")
    bad = TenantNotificationOwnerOutboxWorker(
        lambda: [alice],
        lambda candidate: candidate,
        lambda owner: SimpleNamespace(
            connection_factory=_BaseFactory(),
            dispatch_due=lambda sink, limit: SimpleNamespace(
                claimed=0, provider_accepted=0, retried=0, dead_lettered=0
            ),
        ),
        _Sink(),
    )
    with pytest.raises(PermissionError, match="bound PostgreSQL"):
        bad.run_once()



@pytest.mark.parametrize("lease", [0, -1, 3601, float("inf"), float("nan"), True])
def test_owner_worker_rejects_invalid_lease_duration(lease):
    with pytest.raises(ValueError, match="lease_seconds"):
        TenantNotificationOwnerOutboxWorker(
            lambda: [], lambda candidate: None, lambda owner: None, _Sink(),
            lease_seconds=lease,
        )


def test_owner_worker_passes_configured_lease_to_existing_outbox():
    owner = TenantContext("tenant-lease", "subject")
    outbox = _Outbox(owner)
    worker = TenantNotificationOwnerOutboxWorker(
        lambda: [owner],
        lambda candidate: candidate,
        lambda context: outbox,
        _Sink(),
        lease_seconds=180,
    )
    worker.run_once()
    assert outbox.calls[0][1:] == (50, 180.0)


def test_owner_worker_rejects_backoff_shorter_than_poll_interval():
    with pytest.raises(ValueError, match="failure_backoff_max_seconds"):
        TenantNotificationOwnerOutboxWorker(
            lambda: [], lambda candidate: None, lambda owner: None, _Sink(),
            poll_interval_seconds=10, failure_backoff_max_seconds=5,
        )



def test_owner_worker_uses_interruptible_exponential_backoff_on_cycle_failures():
    worker = TenantNotificationOwnerOutboxWorker(
        lambda: (_ for _ in ()).throw(ConnectionError("database unavailable")),
        lambda candidate: None,
        lambda owner: None,
        _Sink(),
        poll_interval_seconds=2,
        failure_backoff_max_seconds=10,
    )
    waits = []

    def controlled_wait(delay):
        waits.append(delay)
        if len(waits) >= 4:
            worker._stop.set()
        return worker._stop.is_set()

    worker._stop.wait = controlled_wait
    worker.run_forever()

    assert waits == [2.0, 4.0, 8.0, 10.0]
    assert worker.status()["state"] == "STOPPED"
    assert worker.status()["last_error"] == "ConnectionError"



def test_worker_status_is_not_healthy_until_a_recent_successful_cycle():
    cycled = threading.Event()
    worker = TenantNotificationOwnerOutboxWorker(
        lambda: (cycled.set() or []),
        lambda candidate: None,
        lambda owner: None,
        _Sink(),
        poll_interval_seconds=1,
    )
    worker.start()
    try:
        assert cycled.wait(2)
        deadline = time.monotonic() + 2
        snapshot = worker.status()
        while not snapshot["healthy"] and time.monotonic() < deadline:
            time.sleep(0.01)
            snapshot = worker.status()
        assert snapshot["running"] is True
        assert snapshot["state"] == "RUNNING"
        assert snapshot["healthy"] is True
        assert snapshot["consecutive_failures"] == 0
    finally:
        worker.stop(timeout=2)
    assert worker.status()["state"] == "STOPPED"
    assert worker.status()["healthy"] is False



def test_worker_reports_stopping_until_inflight_cycle_really_exits():
    entered = threading.Event()
    release = threading.Event()

    def blocked_owner_provider():
        entered.set()
        release.wait(5)
        return []

    worker = TenantNotificationOwnerOutboxWorker(
        blocked_owner_provider,
        lambda candidate: None,
        lambda owner: None,
        _Sink(),
        poll_interval_seconds=1,
    )
    worker.start()
    assert entered.wait(2)
    worker.stop(timeout=0)
    assert worker.status()["state"] == "STOPPING"
    assert worker.status()["running"] is True
    release.set()
    worker.stop(timeout=2)
    assert worker.status()["state"] == "STOPPED"
    assert worker.status()["running"] is False



def test_foreground_worker_does_not_clear_a_stop_requested_before_loop_start():
    calls = []
    worker = TenantNotificationOwnerOutboxWorker(
        lambda: calls.append("cycle") or [],
        lambda candidate: None,
        lambda owner: None,
        _Sink(),
    )
    worker.stop(timeout=0)
    worker.run_forever()
    assert calls == []
    assert worker.status()["state"] == "STOPPED"
