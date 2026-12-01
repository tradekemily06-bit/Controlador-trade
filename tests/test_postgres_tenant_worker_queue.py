from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from saas.contracts import SaaSRole, TenantContext
from workers.postgres_queue import JobLease, LeaseLostError, PostgresTenantJobQueue


class Cursor:
    def __init__(self, *, row=None, rowcount=1):
        self.row = row
        self.rowcount = rowcount
        self.calls = []

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def execute(self, sql, params=()): self.calls.append((" ".join(sql.split()), params))
    def fetchone(self): return self.row


class Connection:
    def __init__(self, cursor): self._cursor = cursor
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self): return self._cursor


def make_queue(cursor):
    return PostgresTenantJobQueue("postgresql://unit-test", connect_factory=lambda _: Connection(cursor))


def context(tenant="tenant-a"):
    return TenantContext(tenant_id=tenant, subject_id="service-worker", role=SaaSRole.ADMIN)


def test_enqueue_sets_tenant_and_uses_idempotency_conflict_key():
    cursor = Cursor(row=("job-1", '{"x":1}', "refresh"))
    queue = make_queue(cursor)
    job_id = queue.enqueue(context(), idempotency_key="event-1", job_type="refresh", payload={"x": 1})
    assert job_id == "job-1"
    assert cursor.calls[0][1] == ("tenant-a",)
    assert "ON CONFLICT (tenant_id, idempotency_key) DO NOTHING" in cursor.calls[1][0]


def test_enqueue_rejects_reuse_of_key_with_different_payload():
    cursor = Cursor(row=("job-1", '{"x":2}', "refresh"))
    queue = make_queue(cursor)
    with pytest.raises(ValueError, match="different job payload"):
        queue.enqueue(context(), idempotency_key="event-1", job_type="refresh", payload={"x": 1})


def test_claim_returns_lease_with_fencing_token():
    expiry = datetime.now(timezone.utc)
    cursor = Cursor(row=("job-1", "tenant-a", "event-1", "refresh", '{"x":1}', 2, "worker-1", 9, expiry))
    lease = make_queue(cursor).claim(context(), worker_id="worker-1")
    assert lease == JobLease("job-1", "tenant-a", "event-1", "refresh", {"x": 1}, 2, "worker-1", 9, expiry)
    assert "attempts >= max_attempts" in cursor.calls[1][0]
    assert "FOR UPDATE SKIP LOCKED" in cursor.calls[2][0]
    assert "fencing_token = fencing_token + 1" in cursor.calls[2][0]


def test_heartbeat_requires_current_unexpired_fence():
    cursor = Cursor(rowcount=1)
    lease = JobLease("job-1", "tenant-a", "event-1", "refresh", {}, 1, "worker-1", 3, datetime.now(timezone.utc))
    assert make_queue(cursor).heartbeat(context(), lease) is True
    sql, params = cursor.calls[1]
    assert "fencing_token = %s" in sql
    assert params == (30, "tenant-a", "job-1", "worker-1", 3)


def test_completion_rejects_stale_worker_fence():
    cursor = Cursor(rowcount=0)
    lease = JobLease("job-1", "tenant-a", "event-1", "refresh", {}, 1, "worker-1", 2, datetime.now(timezone.utc))
    with pytest.raises(LeaseLostError):
        make_queue(cursor).complete(context(), lease, result={"ok": True})


def test_tenant_context_is_required_and_cross_tenant_lease_rejected():
    cursor = Cursor()
    queue = make_queue(cursor)
    with pytest.raises(PermissionError, match="TenantContext"):
        queue.claim("tenant-a", worker_id="worker-1")
    lease = JobLease("job-1", "tenant-a", "event-1", "refresh", {}, 1, "worker-1", 2, datetime.now(timezone.utc))
    with pytest.raises(PermissionError, match="does not match"):
        queue.heartbeat(context("tenant-b"), lease)
    assert cursor.calls == []


def test_invalid_limits_and_non_json_payloads_are_rejected():
    cursor = Cursor()
    queue = make_queue(cursor)
    with pytest.raises(ValueError):
        queue.claim(context(), worker_id="worker-1", lease_seconds=1)
    with pytest.raises(ValueError, match="valid JSON"):
        queue.enqueue(context(), idempotency_key="event-2", job_type="refresh", payload={"bad": float("nan")})
    assert cursor.calls == []
