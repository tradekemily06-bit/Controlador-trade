"""Foreground entrypoint for a separately supervised tenant notification worker.

The deployment host injects trusted membership enumeration, membership
validation, a per-owner bound PostgreSQL outbox factory, and the delivery
sink. This module deliberately does not discover credentials or create cloud
resources; secrets remain owned by the host's secret provider.
"""
from __future__ import annotations

import signal
import threading
from typing import Any, Callable, Iterable

from integration.tenant_notification_owner_outbox_worker import (
    TenantNotificationOwnerOutboxWorker,
)
from security.tenant_context import TenantContext


def run_tenant_notification_worker(
    *,
    owner_provider: Callable[[], Iterable[Any]],
    owner_validator: Callable[[Any], TenantContext | None],
    outbox_factory: Callable[[TenantContext], Any],
    sink: Any,
    poll_interval_seconds: float = 2.0,
    batch_size: int = 50,
    max_owners_per_cycle: int = 500,
    lease_seconds: float = 60.0,
    failure_backoff_max_seconds: float = 300.0,
) -> dict[str, Any]:
    """Run the owner-scoped worker in the foreground until SIGINT/SIGTERM.

    Intended as the process command target for systemd, Windows service
    wrappers, or a container supervisor. The caller supplies all trusted
    providers; no default identity, SQLite fallback, or global outbox exists.
    """
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("worker service entrypoint must run on the process main thread")

    worker = TenantNotificationOwnerOutboxWorker(
        owner_provider,
        owner_validator,
        outbox_factory,
        sink,
        poll_interval_seconds=poll_interval_seconds,
        batch_size=batch_size,
        max_owners_per_cycle=max_owners_per_cycle,
        lease_seconds=lease_seconds,
        failure_backoff_max_seconds=failure_backoff_max_seconds,
    )
    previous_handlers = {}

    def request_stop(_signum, _frame):
        worker.stop(timeout=0)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_stop)
        worker.run_forever()
    finally:
        worker.stop(timeout=5)
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return worker.status()
