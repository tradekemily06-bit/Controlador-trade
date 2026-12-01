from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
from security.postgres_tenant_context import postgres_tenant_assertion_scope
from security.tenant_context import TenantContext, require_tenant_context
from workers.postgres_tenant_queue import PostgresTenantJobQueue, TenantJobLease


JobHandler = Callable[[TenantJobLease, threading.Event], Mapping[str, Any] | None]


class TenantWorkerRunner:
    """Run one authenticated tenant+subject job at a time with fenced heartbeats.

    The context provider is a trusted server-side scheduler/identity component.
    Never populate it directly from request bodies or unverified job payloads.
    """

    def __init__(
        self,
        queue: PostgresTenantJobQueue,
        signer: PostgresTenantAssertionSigner,
        *,
        worker_id: str,
        tenant_context_provider: Callable[[], Iterable[TenantContext]],
        handlers: Mapping[str, JobHandler],
        lease_seconds: int = 30,
        heartbeat_interval_seconds: int = 5,
    ) -> None:
        if not isinstance(queue, PostgresTenantJobQueue):
            raise TypeError("queue must be a PostgresTenantJobQueue")
        if getattr(queue, "ready_for_production", False) is not True:
            raise RuntimeError("tenant worker queue is not production-ready")
        if not isinstance(signer, PostgresTenantAssertionSigner):
            raise TypeError("signer must be a PostgresTenantAssertionSigner")
        if not isinstance(worker_id, str) or not worker_id.strip() or len(worker_id) > 128:
            raise ValueError("worker_id is invalid")
        if not callable(tenant_context_provider):
            raise ValueError("trusted tenant_context_provider is required")
        if not isinstance(handlers, Mapping):
            raise ValueError("handlers must be a mapping")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 5 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be between 5 and 300")
        if (
            isinstance(heartbeat_interval_seconds, bool)
            or not isinstance(heartbeat_interval_seconds, int)
            or not 1 <= heartbeat_interval_seconds <= max(1, lease_seconds // 2)
        ):
            raise ValueError("heartbeat interval must be positive and shorter than the lease")
        self.queue = queue
        self.signer = signer
        self.worker_id = worker_id.strip()
        self.tenant_context_provider = tenant_context_provider
        self.handlers = dict(handlers)
        self.lease_seconds = lease_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds

    def _scope(self, context: TenantContext):
        verified = require_tenant_context(context)
        assertion = self.signer.issue(
            tenant_id=verified.tenant_id,
            subject_id=verified.subject_id,
        )
        return postgres_tenant_assertion_scope(assertion)

    def run_once(self) -> bool:
        """Claim and process at most one job across trusted tenant contexts."""
        contexts = tuple(self.tenant_context_provider())
        for context in contexts:
            require_tenant_context(context)
            with self._scope(context):
                lease = self.queue.claim(
                    context,
                    worker_id=self.worker_id,
                    lease_seconds=self.lease_seconds,
                )
            if lease is None:
                continue
            self._execute(context, lease)
            return True
        return False

    def _execute(self, context: TenantContext, lease: TenantJobLease) -> None:
        lease_lost = threading.Event()
        stop_heartbeat = threading.Event()

        def heartbeat_loop() -> None:
            while not stop_heartbeat.wait(self.heartbeat_interval_seconds):
                try:
                    # A fresh short-lived assertion is issued in the heartbeat thread.
                    with self._scope(context):
                        alive = self.queue.heartbeat(
                            context, lease, lease_seconds=self.lease_seconds
                        )
                except Exception:
                    alive = False
                if not alive:
                    lease_lost.set()
                    return

        heartbeat = threading.Thread(
            target=heartbeat_loop,
            name=f"tenant-worker-heartbeat-{self.worker_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            handler = self.handlers.get(lease.job_type)
            if handler is None:
                raise LookupError("NO_HANDLER")
            with self._scope(context):
                result = handler(lease, lease_lost)
            stop_heartbeat.set()
            heartbeat.join(timeout=max(1, self.heartbeat_interval_seconds + 1))
            if heartbeat.is_alive():
                lease_lost.set()
            if lease_lost.is_set():
                return
            with self._scope(context):
                completed = self.queue.complete(context, lease, result=result)
            if not completed:
                lease_lost.set()
        except Exception as exc:
            stop_heartbeat.set()
            heartbeat.join(timeout=max(1, self.heartbeat_interval_seconds + 1))
            if heartbeat.is_alive():
                lease_lost.set()
            if not lease_lost.is_set():
                error_code = "NO_HANDLER" if isinstance(exc, LookupError) else type(exc).__name__[:128]
                try:
                    with self._scope(context):
                        failed = self.queue.fail(
                            context,
                            lease,
                            error_code=error_code,
                            retry_delay_seconds=5,
                        )
                    if not failed:
                        lease_lost.set()
                except Exception:
                    lease_lost.set()
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=max(1, self.heartbeat_interval_seconds + 1))
