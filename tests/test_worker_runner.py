from __future__ import annotations

from datetime import datetime, timezone

from saas.contracts import SaaSRole, TenantContext
from workers.postgres_queue import JobLease, LeaseLostError
from workers.runner import WorkerRunner


class FakeQueue:
    def __init__(self, lease=None):
        self.lease = lease
        self.calls = []

    def claim(self, context, **kwargs):
        self.calls.append(("claim", context.tenant_id, kwargs))
        lease, self.lease = self.lease, None
        return lease

    def heartbeat(self, context, lease, **kwargs):
        self.calls.append(("heartbeat", lease.fencing_token))
        return True

    def complete(self, context, lease, *, result):
        self.calls.append(("complete", result))

    def fail(self, context, lease, *, error_code, retry_delay_seconds):
        self.calls.append(("fail", error_code, retry_delay_seconds))


def ctx():
    return TenantContext(subject_id="worker-service", tenant_id="tenant-a", role=SaaSRole.ADMIN)


def lease(job_type="refresh"):
    return JobLease(
        job_id="00000000-0000-0000-0000-000000000001",
        tenant_id="tenant-a",
        idempotency_key="event-1",
        job_type=job_type,
        payload={"symbol": "EURUSD"},
        attempts=1,
        worker_id="worker-1",
        fencing_token=7,
        lease_expires_at=datetime.now(timezone.utc),
    )


def test_runner_claims_and_completes_one_job():
    queue = FakeQueue(lease())
    runner = WorkerRunner(
        queue=queue, worker_id="worker-1", tenant_contexts=lambda: [ctx()],
        handlers={"refresh": lambda job, lost: {"processed": job.idempotency_key}},
    )
    assert runner.run_once() is True
    assert ("complete", {"processed": "event-1"}) in queue.calls


def test_runner_marks_handler_failure_for_retry():
    queue = FakeQueue(lease())
    def fail_handler(job, lost):
        raise TimeoutError("sensitive detail should not be persisted")
    runner = WorkerRunner(
        queue=queue, worker_id="worker-1", tenant_contexts=lambda: [ctx()],
        handlers={"refresh": fail_handler}, retry_delay_seconds=45,
    )
    assert runner.run_once() is True
    assert ("fail", "TimeoutError", 45) in queue.calls


def test_runner_rejects_unknown_job_type_without_running_handler():
    queue = FakeQueue(lease("unknown"))
    runner = WorkerRunner(
        queue=queue, worker_id="worker-1", tenant_contexts=lambda: [ctx()],
        handlers={"refresh": lambda job, lost: {"ok": True}},
    )
    runner.run_once()
    assert ("fail", "UNSUPPORTED_JOB_TYPE", 0) in queue.calls


def test_runner_does_not_complete_when_handler_observes_lost_lease():
    queue = FakeQueue(lease())
    def lost_handler(job, lost):
        lost.set()
        return {"ok": True}
    runner = WorkerRunner(
        queue=queue, worker_id="worker-1", tenant_contexts=lambda: [ctx()],
        handlers={"refresh": lost_handler},
    )
    runner.run_once()
    assert not any(call[0] == "complete" for call in queue.calls)


def test_runner_requires_canonical_tenant_context():
    queue = FakeQueue(lease())
    runner = WorkerRunner(
        queue=queue, worker_id="worker-1", tenant_contexts=lambda: ["tenant-a"],
        handlers={"refresh": lambda job, lost: {"ok": True}},
    )
    try:
        runner.run_once()
    except PermissionError as exc:
        assert "untrusted context" in str(exc)
    else:
        raise AssertionError("untrusted tenant context was accepted")
    assert queue.calls == []
