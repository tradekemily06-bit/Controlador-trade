from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Iterable

from security.postgres_tenant_context import BoundPostgresTenantAssertionConnectionFactory
from security.tenant_context import TenantContext


class TenantNotificationOwnerOutboxWorker:
    """Dispatch the shared PostgreSQL outbox one verified owner at a time.

    Each owner gets an outbox instance whose connection factory is bound to
    that exact tenant/subject assertion. PostgreSQL RLS therefore scopes the
    existing SKIP LOCKED lease query; this worker never performs a global
    cross-tenant claim and never creates another queue.
    """

    def __init__(
        self,
        owner_provider: Callable[[], Iterable[Any]],
        owner_validator: Callable[[Any], TenantContext | None],
        outbox_factory: Callable[[TenantContext], Any],
        sink: Any,
        *,
        poll_interval_seconds: float = 2.0,
        batch_size: int = 50,
        max_owners_per_cycle: int = 500,
        lease_seconds: float = 60.0,
        failure_backoff_max_seconds: float = 300.0,
    ) -> None:
        if not callable(owner_provider) or not callable(owner_validator) or not callable(outbox_factory):
            raise ValueError("trusted owner provider, validator and bound outbox factory are required")
        if not callable(getattr(sink, "deliver", None)):
            raise ValueError("tenant-aware notification sink is required")
        if isinstance(poll_interval_seconds, bool) or not isinstance(poll_interval_seconds, (int, float)):
            raise ValueError("poll interval must be finite and positive")
        interval = float(poll_interval_seconds)
        if not math.isfinite(interval) or not 0 < interval <= 3600:
            raise ValueError("poll interval must be finite and between 0 and 3600 seconds")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 1000:
            raise ValueError("batch size must be between 1 and 1000")
        if isinstance(max_owners_per_cycle, bool) or not isinstance(max_owners_per_cycle, int) or not 1 <= max_owners_per_cycle <= 10000:
            raise ValueError("owner limit must be between 1 and 10000")
        lease = float(lease_seconds) if not isinstance(lease_seconds, bool) and isinstance(lease_seconds, (int, float)) else float("nan")
        if not math.isfinite(lease) or not 1 <= lease <= 3600:
            raise ValueError("lease_seconds must be finite and between 1 and 3600")
        backoff_max = float(failure_backoff_max_seconds) if not isinstance(failure_backoff_max_seconds, bool) and isinstance(failure_backoff_max_seconds, (int, float)) else float("nan")
        if not math.isfinite(backoff_max) or not interval <= backoff_max <= 3600:
            raise ValueError("failure_backoff_max_seconds must be finite, at least the poll interval and at most 3600")
        self.owner_provider = owner_provider
        self.owner_validator = owner_validator
        self.outbox_factory = outbox_factory
        self.sink = sink
        self.poll_interval_seconds = interval
        self.batch_size = batch_size
        self.max_owners_per_cycle = max_owners_per_cycle
        self.lease_seconds = lease
        self.failure_backoff_max_seconds = backoff_max
        self._consecutive_failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_error: str | None = None
        self._last_result: dict[str, int] | None = None
        self._last_cycle_at: float | None = None

    def run_once(self) -> dict[str, int]:
        candidates = self.owner_provider()
        if candidates is None:
            raise RuntimeError("trusted owner provider returned no iterable")
        totals = {"owners": 0, "claimed": 0, "provider_accepted": 0, "retried": 0, "dead_lettered": 0}
        seen: set[tuple[str, str]] = set()
        for candidate in candidates:
            owner = self.owner_validator(candidate)
            if not isinstance(owner, TenantContext):
                raise PermissionError("notification owner is not authenticated and authorized")
            key = (owner.tenant_id, owner.subject_id)
            if key in seen:
                continue
            seen.add(key)
            totals["owners"] += 1
            if totals["owners"] > self.max_owners_per_cycle:
                raise RuntimeError("notification owner provider exceeded cycle limit")
            outbox = self.outbox_factory(owner)
            connection_factory = getattr(outbox, "connection_factory", None)
            if not isinstance(connection_factory, BoundPostgresTenantAssertionConnectionFactory):
                raise PermissionError("notification outbox must use a bound PostgreSQL tenant assertion factory")
            if (connection_factory.tenant_id, connection_factory.subject_id) != key:
                raise PermissionError("notification outbox assertion does not match verified owner")
            if connection_factory.shared_database is not True or connection_factory.production_durable is not True:
                raise RuntimeError("notification outbox requires shared durable PostgreSQL attestation")
            dispatch = getattr(outbox, "dispatch_due", None)
            if not callable(dispatch):
                raise TypeError("owner outbox must implement dispatch_due")
            result = dispatch(
                self.sink,
                limit=self.batch_size,
                lease_seconds=self.lease_seconds,
            )
            for name in ("claimed", "provider_accepted", "retried", "dead_lettered"):
                value = getattr(result, name, None)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise RuntimeError("owner outbox returned invalid dispatch counters")
                totals[name] += value
        return totals

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="tenant-notification-owner-outbox", daemon=True
            )
            self._thread.start()

    def run_forever(self) -> None:
        current = threading.current_thread()
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._thread is not current:
                raise RuntimeError("tenant notification owner worker is already running")
            self._stop.clear()
            self._thread = current
        try:
            self._run()
        finally:
            with self._lock:
                if self._thread is current:
                    self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                result = self.run_once()
                error = None
                with self._lock:
                    self._consecutive_failures = 0
                wait_seconds = self.poll_interval_seconds
            except Exception as exc:
                result = {"owners": 0, "claimed": 0, "provider_accepted": 0, "retried": 0, "dead_lettered": 0}
                error = type(exc).__name__
                with self._lock:
                    self._consecutive_failures += 1
                    failures = self._consecutive_failures
                exponent = min(max(0, failures - 1), 10)
                wait_seconds = min(
                    self.poll_interval_seconds * (2 ** exponent),
                    self.failure_backoff_max_seconds,
                )
            with self._lock:
                self._last_result = result
                self._last_error = error
                self._last_cycle_at = time.time()
            self._stop.wait(wait_seconds)

    def stop(self, timeout: float = 5.0) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("stop timeout must be finite and non-negative")
        value = float(timeout)
        if not math.isfinite(value) or not 0 <= value <= 3600:
            raise ValueError("stop timeout must be between 0 and 3600 seconds")
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=value)
            with self._lock:
                if self._thread is thread and not thread.is_alive():
                    self._thread = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            thread = self._thread
            running = bool(thread is not None and thread.is_alive())
            last_error = self._last_error
            result = dict(self._last_result) if self._last_result is not None else None
            last_cycle_at = self._last_cycle_at
        age = None if last_cycle_at is None else max(0.0, time.time() - last_cycle_at)
        stop_requested = self._stop.is_set()
        stale_after = max(30.0, self.poll_interval_seconds * 5)
        state = "STOPPED" if not running and stop_requested else (
            "STOPPING" if running and stop_requested else
            "STOPPED" if not running else
            "DEGRADED" if last_error is not None else
            "STARTING" if last_cycle_at is None else
            "DEGRADED" if age is not None and age > stale_after else
            "RUNNING"
        )
        healthy = state == "RUNNING" and last_error is None and age is not None and age <= stale_after
        with self._lock:
            consecutive_failures = self._consecutive_failures
        return {
            "configured": True, "running": running, "healthy": healthy,
            "state": state, "stop_requested": stop_requested,
            "consecutive_failures": consecutive_failures,
            "last_error": last_error, "last_result": result,
            "last_cycle_at": last_cycle_at, "last_cycle_age_seconds": age,
            "stale_after_seconds": stale_after,
        }
