"""Foreground entrypoint for a separately supervised tenant notification worker.

The deployment host injects trusted membership enumeration, membership
validation, a per-owner bound PostgreSQL outbox factory, and the delivery
sink. This module deliberately does not discover credentials or create cloud
resources; secrets remain owned by the host's secret provider.
"""
from __future__ import annotations

import math
import signal
import threading
from typing import Any, Callable, Iterable, Mapping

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
    health_reporter: Callable[[Mapping[str, Any]], None] | None = None,
    health_poll_interval_seconds: float = 5.0,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run the owner-scoped worker in the foreground until stop or signal.

    stop_requested is an optional host-owned cooperative stop probe. It is
    polled by the health thread, never by request data. The service manager
    still owns the hard termination deadline for a stuck provider call.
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
    if health_reporter is not None and not callable(health_reporter):
        raise ValueError("health_reporter must be callable")
    if stop_requested is not None and not callable(stop_requested):
        raise ValueError("stop_requested must be callable")
    if isinstance(health_poll_interval_seconds, bool) or not isinstance(health_poll_interval_seconds, (int, float)):
        raise ValueError("health_poll_interval_seconds must be finite and positive")
    health_interval = float(health_poll_interval_seconds)
    if not math.isfinite(health_interval) or not 0.5 <= health_interval <= 300:
        raise ValueError("health_poll_interval_seconds must be between 0.5 and 300 seconds")

    previous_handlers = {}
    health_stop = threading.Event()
    health_failure: list[str] = []

    def request_stop(_signum, _frame):
        worker.stop(timeout=0)

    def report_health():
        while not health_stop.is_set():
            if stop_requested is not None:
                try:
                    if stop_requested():
                        worker.stop(timeout=0)
                        return
                except Exception as exc:
                    health_failure.append(type(exc).__name__)
                    worker.stop(timeout=0)
                    return
            snapshot = worker.status()
            if not snapshot.get("running"):
                health_stop.wait(min(0.25, health_interval))
                continue
            try:
                if health_reporter is not None:
                    health_reporter(snapshot)
            except Exception as exc:
                health_failure.append(type(exc).__name__)
                worker.stop(timeout=0)
                return
            health_stop.wait(health_interval)

    reporter_thread = None
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_stop)
        if health_reporter is not None or stop_requested is not None:
            reporter_thread = threading.Thread(
                target=report_health,
                name="tenant-notification-health-reporter",
                daemon=True,
            )
            reporter_thread.start()
        worker.run_forever()
    finally:
        worker.stop(timeout=5)
        health_stop.set()
        if reporter_thread is not None:
            reporter_thread.join(timeout=max(1.0, health_interval + 1.0))
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    result = worker.status()
    if health_reporter is not None:
        result["health_reporter_error"] = health_failure[-1] if health_failure else None
    if stop_requested is not None:
        result["stop_probe_error"] = health_failure[-1] if health_failure else None
    return result
