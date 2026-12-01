from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from saas.contracts import TenantContext
from workers.postgres_queue import JobLease, LeaseLostError, PostgresTenantJobQueue


JobHandler = Callable[[JobLease, threading.Event], dict[str, Any]]


class WorkerRunner:
    """Single-job worker loop; scale horizontally with independent processes.

    Handlers receive a lease-lost event and must stop before starting further
    external side effects when it is set. Queue completion remains fenced even
    if a handler ignores cancellation, but external systems need their own
    idempotency/reconciliation protection.
    """

    def __init__(
        self,
        *,
        queue: PostgresTenantJobQueue,
        worker_id: str,
        tenant_contexts: Callable[[], Iterable[TenantContext]],
        handlers: Mapping[str, JobHandler],
        lease_seconds: int = 30,
        poll_interval_seconds: float = 2.0,
        retry_delay_seconds: int = 30,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id is required")
        if not callable(tenant_contexts):
            raise ValueError("tenant_contexts must be callable")
        if not isinstance(handlers, Mapping) or not handlers:
            raise ValueError("at least one job handler is required")
        if any(not isinstance(name, str) or not name.strip() or not callable(handler) for name, handler in handlers.items()):
            raise ValueError("every job type must have a callable handler")
        if not isinstance(lease_seconds, int) or isinstance(lease_seconds, bool) or not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 5 and 3600")
        if not isinstance(poll_interval_seconds, (int, float)) or isinstance(poll_interval_seconds, bool) or not 0.1 <= poll_interval_seconds <= 60:
            raise ValueError("poll_interval_seconds must be between 0.1 and 60")
        if not isinstance(retry_delay_seconds, int) or isinstance(retry_delay_seconds, bool) or not 0 <= retry_delay_seconds <= 86400:
            raise ValueError("retry_delay_seconds must be between 0 and 86400")
        self.queue = queue
        self.worker_id = worker_id.strip()
        self.tenant_contexts = tenant_contexts
        self.handlers = dict(handlers)
        self.lease_seconds = lease_seconds
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.retry_delay_seconds = retry_delay_seconds
        self._stop = threading.Event()

    def stop(self) -> None:
        """Request graceful stop after the currently executing handler returns."""
        self._stop.set()

    def run_once(self) -> bool:
        """Claim and process at most one job; return False when no work was found."""
        for context in self.tenant_contexts():
            if self._stop.is_set():
                return False
            if not isinstance(context, TenantContext):
                raise PermissionError("tenant context provider returned an untrusted context")
            context.validate()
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

    def _execute(self, context: TenantContext, lease: JobLease) -> None:
        handler = self.handlers.get(lease.job_type)
        if handler is None:
            try:
                self.queue.fail(
                    context, lease, error_code="UNSUPPORTED_JOB_TYPE",
                    retry_delay_seconds=0,
                )
            except LeaseLostError:
                pass
            return

        heartbeat_stop = threading.Event()
        lease_lost = threading.Event()
        heartbeat_interval = max(1.0, min(self.lease_seconds / 3.0, 10.0))

        def heartbeat_loop() -> None:
            while not heartbeat_stop.wait(heartbeat_interval):
                try:
                    if not self.queue.heartbeat(
                        context, lease, lease_seconds=self.lease_seconds
                    ):
                        lease_lost.set()
                        return
                except Exception:
                    # A heartbeat outage is treated as loss of ownership.
                    lease_lost.set()
                    return

        heartbeat_thread = threading.Thread(
            target=heartbeat_loop,
            name=f"lease-heartbeat-{self.worker_id}",
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            result = handler(lease, lease_lost)
            if lease_lost.is_set():
                return
            if not isinstance(result, dict):
                raise ValueError("job handler must return a JSON object")
            self.queue.complete(context, lease, result=result)
        except LeaseLostError:
            lease_lost.set()
        except Exception as exc:
            if lease_lost.is_set():
                return
            error_code = type(exc).__name__[:128] or "HANDLER_ERROR"
            try:
                self.queue.fail(
                    context, lease, error_code=error_code,
                    retry_delay_seconds=self.retry_delay_seconds,
                )
            except LeaseLostError:
                lease_lost.set()
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=max(1.0, heartbeat_interval + 1.0))

    def run_forever(self) -> None:
        """Poll until stop() is requested; idle waits are interruptible."""
        while not self._stop.is_set():
            if not self.run_once():
                self._stop.wait(self.poll_interval_seconds)
