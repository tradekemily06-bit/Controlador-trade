from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Iterable

from security.tenant_context import TenantContext


class TenantPushReceiptMaintenanceWorker:
    """Supervised, owner-scoped retention cleanup for push receipt records.

    The context provider is a trusted server-side adapter. It must return only
    identities whose tenant and subject have already been authenticated and
    authorized by the host. This worker never discovers tenants or widens scope.
    """

    def __init__(
        self,
        receipt_service: Any,
        context_provider: Callable[[], Iterable[Any]],
        context_validator: Callable[[Any], TenantContext | None],
        *,
        interval_seconds: float = 3600.0,
        retention_seconds: int = 30 * 86400,
        batch_size: int = 500,
        max_owners_per_cycle: int = 100,
    ) -> None:
        if not callable(getattr(receipt_service, "prune_expired", None)):
            raise ValueError("receipt service must implement prune_expired")
        if not callable(context_provider):
            raise ValueError("owner context provider is required")
        if not callable(context_validator):
            raise ValueError("trusted owner context validator is required")
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)):
            raise ValueError("interval_seconds must be finite and positive")
        interval = float(interval_seconds)
        if not math.isfinite(interval) or not 60 <= interval <= 7 * 86400:
            raise ValueError("interval_seconds must be between 60 seconds and 7 days")
        if isinstance(retention_seconds, bool) or not isinstance(retention_seconds, int):
            raise ValueError("retention_seconds must be an integer")
        if not 0 <= retention_seconds <= 365 * 86400:
            raise ValueError("retention_seconds must be between zero and one year")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 5000:
            raise ValueError("batch_size must be between 1 and 5000")
        if isinstance(max_owners_per_cycle, bool) or not isinstance(max_owners_per_cycle, int):
            raise ValueError("max_owners_per_cycle must be an integer")
        if not 1 <= max_owners_per_cycle <= 10000:
            raise ValueError("max_owners_per_cycle must be between 1 and 10000")
        self.receipt_service = receipt_service
        self.context_provider = context_provider
        self.context_validator = context_validator
        self.interval_seconds = interval
        self.retention_seconds = retention_seconds
        self.batch_size = batch_size
        self.max_owners_per_cycle = max_owners_per_cycle
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_error: str | None = None
        self._last_cycle_at: float | None = None
        self._last_removed = 0
        self._last_owners = 0

    def run_once(self) -> dict[str, int]:
        contexts = self.context_provider()
        if contexts is None:
            raise RuntimeError("trusted owner context provider returned no iterable")
        removed = owners = 0
        seen: set[tuple[str, str]] = set()
        for context in contexts:
            owner = self.context_validator(context)
            if not isinstance(owner, TenantContext):
                raise PermissionError("owner context was not authenticated and authorized")
            key = (owner.tenant_id, owner.subject_id)
            if key in seen:
                continue
            seen.add(key)
            owners += 1
            if owners > self.max_owners_per_cycle:
                raise RuntimeError("trusted owner context provider exceeded the configured cycle limit")
            removed += self.receipt_service.prune_expired(
                owner,
                retention_seconds=self.retention_seconds,
                limit=self.batch_size,
            )
        return {"owners": owners, "removed": removed}

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="tenant-push-receipt-maintenance",
                daemon=True,
            )
            self._thread.start()

    def run_forever(self) -> None:
        """Run the maintenance loop in the foreground of a dedicated process."""
        current = threading.current_thread()
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._thread is not current:
                raise RuntimeError("tenant push receipt maintenance worker is already running")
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
            except Exception as exc:
                result = {"owners": 0, "removed": 0}
                error = type(exc).__name__
            with self._lock:
                self._last_error = error
                self._last_cycle_at = time.time()
                self._last_owners = result["owners"]
                self._last_removed = result["removed"]
            self._stop.wait(self.interval_seconds)

    def stop(self, timeout: float = 5.0) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be finite and non-negative")
        timeout_value = float(timeout)
        if not math.isfinite(timeout_value) or not 0 <= timeout_value <= 3600:
            raise ValueError("timeout must be between zero and 3600 seconds")
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout_value)
            with self._lock:
                if self._thread is thread and not thread.is_alive():
                    self._thread = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            thread = self._thread
            running = bool(thread is not None and thread.is_alive())
            last_error = self._last_error
            last_cycle_at = self._last_cycle_at
            owners = self._last_owners
            removed = self._last_removed
        age = None if last_cycle_at is None else max(0.0, time.time() - last_cycle_at)
        if not running:
            state = "STOPPED"
        elif last_error is not None:
            state = "DEGRADED"
        elif last_cycle_at is None:
            state = "STARTING"
        elif age is not None and age > max(300.0, self.interval_seconds * 2):
            state = "DEGRADED"
        else:
            state = "RUNNING"
        return {
            "configured": True,
            "running": running,
            "state": state,
            "last_error": last_error,
            "last_cycle_at": last_cycle_at,
            "last_cycle_age_seconds": age,
            "owners_processed": owners,
            "receipts_removed": removed,
        }
