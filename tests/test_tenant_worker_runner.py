from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
from security.postgres_tenant_context import current_postgres_tenant_assertion
from security.tenant_context import TenantContext
from workers.postgres_tenant_queue import PostgresTenantJobQueue, TenantJobLease
from workers.tenant_worker_runner import TenantWorkerRunner


class FakeQueue(PostgresTenantJobQueue):
    def __init__(self, lease):
        self.lease = lease
        self.ready_for_production = True
        self.claimed = []
        self.completed = []
        self.failed = []
        self.heartbeats = 0

    def claim(self, context, *, worker_id, lease_seconds=30):
        assert current_postgres_tenant_assertion() is not None
        self.claimed.append((context, worker_id))
        return self.lease

    def heartbeat(self, context, lease, *, lease_seconds=30):
        assert current_postgres_tenant_assertion() is not None
        self.heartbeats += 1
        return True

    def complete(self, context, lease, *, result=None):
        assert current_postgres_tenant_assertion() is not None
        self.completed.append((context, lease, result))
        return True

    def fail(self, context, lease, *, error_code, retry_delay_seconds=5):
        assert current_postgres_tenant_assertion() is not None
        self.failed.append((context, lease, error_code))
        return True


def _signer():
    return PostgresTenantAssertionSigner(
        key_id="worker-test-key",
        secret=b"0123456789abcdef0123456789abcdef",
        audience="controlador-postgres-rls",
        issuer="https://worker-issuer.example",
        ttl_seconds=60,
    )


def _lease(context):
    return TenantJobLease(
        job_id="job-1",
        tenant_id=context.tenant_id,
        subject_id=context.subject_id,
        job_type="TEST",
        payload={"ok": True},
        worker_id="worker-1",
        attempts=1,
        fencing_token=1,
        lease_expires_at=datetime.now(timezone.utc),
    )


def test_worker_handler_and_completion_run_inside_fresh_signed_scope():
    context = TenantContext("tenant-a", "alice")
    queue = FakeQueue(_lease(context))
    observed = []

    def handler(lease, lease_lost):
        observed.append(current_postgres_tenant_assertion())
        assert lease_lost.is_set() is False
        return {"processed": lease.job_id}

    runner = TenantWorkerRunner(
        queue,
        _signer(),
        worker_id="worker-1",
        tenant_context_provider=lambda: [context],
        handlers={"TEST": handler},
        lease_seconds=10,
        heartbeat_interval_seconds=1,
    )

    assert runner.run_once() is True
    assert observed and observed[0]
    assert queue.claimed == [(context, "worker-1")]
    assert queue.completed[0][2] == {"processed": "job-1"}
    assert current_postgres_tenant_assertion() is None


def test_worker_without_handler_fails_job_inside_signed_scope():
    context = TenantContext("tenant-a", "alice")
    queue = FakeQueue(_lease(context))
    runner = TenantWorkerRunner(
        queue,
        _signer(),
        worker_id="worker-1",
        tenant_context_provider=lambda: [context],
        handlers={},
        lease_seconds=10,
        heartbeat_interval_seconds=1,
    )

    assert runner.run_once() is True
    assert queue.failed[0][2] == "NO_HANDLER"
    assert current_postgres_tenant_assertion() is None


def test_worker_rejects_unsafe_heartbeat_interval():
    context = TenantContext("tenant-a", "alice")
    with pytest.raises(ValueError, match="heartbeat interval"):
        TenantWorkerRunner(
            FakeQueue(_lease(context)),
            _signer(),
            worker_id="worker-1",
            tenant_context_provider=lambda: [context],
            handlers={"TEST": lambda lease, lost: None},
            lease_seconds=10,
            heartbeat_interval_seconds=6,
        )


def test_worker_queue_rejects_unscoped_connection_factory():
    class UnscopedFactory:
        shared_database = True
        production_durable = False

        def __call__(self):
            raise AssertionError("factory must not be called")

    with pytest.raises(RuntimeError, match="request-scoped"):
        PostgresTenantJobQueue(UnscopedFactory())
