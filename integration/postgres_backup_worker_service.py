"""Foreground lifecycle for a separately supervised PostgreSQL backup worker.

The deployment host injects a fully configured worker. This module does not
select a cloud provider, load credentials, provision infrastructure, or start
the HTTP application. Its process-health signal is distinct from backup
readiness.
"""
from __future__ import annotations

import math
import signal
import threading
import time
from typing import Any, Callable, Mapping


def run_postgres_backup_worker_service(
    worker: Any,
    *,
    idle_interval_seconds: float = 5.0,
    failure_backoff_max_seconds: float = 300.0,
    health_reporter: Callable[[Mapping[str, Any]], None] | None = None,
    health_poll_interval_seconds: float = 5.0,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run one worker loop until SIGINT/SIGTERM or a host stop request.

    This service reports process liveness only. It always publishes
    backup_readiness=False because production readiness additionally requires
    independent schema, identity, heartbeat, restore, and RPO/RTO evidence.
    """
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("worker service entrypoint must run on the process main thread")
    if not callable(getattr(worker, "run_once", None)):
        raise TypeError("worker must expose run_once")
    if health_reporter is not None and not callable(health_reporter):
        raise ValueError("health_reporter must be callable")
    if stop_requested is not None and not callable(stop_requested):
        raise ValueError("stop_requested must be callable")

    def bounded_interval(value: Any, name: str, minimum: float, maximum: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be finite and within safe bounds")
        number = float(value)
        if not math.isfinite(number) or not minimum <= number <= maximum:
            raise ValueError(f"{name} must be finite and within safe bounds")
        return number

    idle_interval = bounded_interval(idle_interval_seconds, "idle_interval_seconds", 0.1, 300.0)
    failure_backoff = bounded_interval(
        failure_backoff_max_seconds, "failure_backoff_max_seconds", 1.0, 3600.0
    )
    health_interval = bounded_interval(
        health_poll_interval_seconds, "health_poll_interval_seconds", 0.5, 300.0
    )
    if failure_backoff < idle_interval:
        raise ValueError("failure_backoff_max_seconds must be at least idle_interval_seconds")

    stop_event = threading.Event()
    previous_handlers: dict[int, Any] = {}
    state = {
        "state": "STARTING",
        "process_healthy": False,
        "backup_readiness": False,
        "last_cycle_status": None,
        "last_cycle_age_seconds": None,
        "cycle_in_progress": False,
        "cycle_started_at_unix": None,
        "consecutive_failures": 0,
        "last_error_type": None,
    }
    last_cycle_monotonic: float | None = None
    last_health_monotonic = 0.0
    # State snapshots and transitions are shared with the heartbeat thread.
    # The report lock serializes publication; the state lock makes each snapshot
    # internally consistent while the main loop updates multiple fields.
    report_lock = threading.Lock()
    state_lock = threading.Lock()

    def update_state(**changes: Any) -> None:
        with state_lock:
            state.update(changes)

    def read_state(key: str) -> Any:
        with state_lock:
            return state[key]

    def snapshot() -> dict[str, Any]:
        with state_lock:
            age = (
                None
                if last_cycle_monotonic is None
                else max(0.0, time.monotonic() - last_cycle_monotonic)
            )
            result = dict(state)
            result["last_cycle_age_seconds"] = age
            result["backup_readiness"] = False
            return result

    def report(force: bool = False) -> None:
        nonlocal last_health_monotonic
        with report_lock:
            now = time.monotonic()
            if health_reporter is None or (not force and now - last_health_monotonic < health_interval):
                return
            health_reporter(snapshot())
            last_health_monotonic = now

    def request_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_stop)

        # The process is live once the service loop is active, even before its
        # first backup cycle completes. Backup readiness remains independently gated.
        update_state(state="RUNNING", process_healthy=True)
        report(force=True)
        while not stop_event.is_set():
            if stop_requested is not None and stop_requested():
                stop_event.set()
                break
            try:
                cycle_heartbeat_stop = threading.Event()
                heartbeat_errors: list[BaseException] = []
    
                def publish_cycle_heartbeat() -> None:
                    while not cycle_heartbeat_stop.wait(health_interval):
                        try:
                            report(force=True)
                        except BaseException as exc:
                            heartbeat_errors.append(exc)
                            stop_event.set()
                            return
    
                update_state(cycle_in_progress=True, cycle_started_at_unix=time.time())
                # Respect the report throttle for repeated identical RUNNING
                # snapshots. The heartbeat thread publishes during long cycles,
                # while state transitions are still forced below.
                report()
                heartbeat_thread = threading.Thread(
                    target=publish_cycle_heartbeat,
                    name="postgres-backup-health-heartbeat",
                    daemon=True,
                )
                heartbeat_thread.start()
                try:
                    result = worker.run_once()
                finally:
                    cycle_heartbeat_stop.set()
                    heartbeat_thread.join(timeout=max(1.0, health_interval * 2))
                    update_state(cycle_in_progress=False)
                if heartbeat_thread.is_alive():
                    stop_event.set()
                    raise RuntimeError("backup worker health heartbeat did not stop cleanly")
                if heartbeat_errors:
                    raise RuntimeError("backup worker health reporting failed") from heartbeat_errors[0]
                if not isinstance(result, Mapping):
                    raise RuntimeError("backup worker returned an invalid cycle result")
                status = result.get("status")
                if status not in {"IDLE", "COMPLETED", "LEASE_LOST", "RETRY", "FAILED"}:
                    raise RuntimeError("backup worker returned an unknown cycle status")
                previous_state = read_state("state")
                previous_status = read_state("last_cycle_status")
                with state_lock:
                    last_cycle_monotonic = time.monotonic()
                if status in {"RETRY", "FAILED", "LEASE_LOST"}:
                    # The process is alive, but no verified backup completion
                    # occurred. A lost lease is not counted as a pipeline
                    # exception, yet it must not be reported as a healthy cycle.
                    is_pipeline_failure = status in {"RETRY", "FAILED"}
                    failures = int(read_state("consecutive_failures"))
                    if is_pipeline_failure:
                        failures += 1
                    update_state(**{
                        "state": "DEGRADED",
                        "process_healthy": True,
                        "last_cycle_status": status,
                        "consecutive_failures": failures,
                        "last_error_type": (
                            "BackupCycle" + status.title()
                            if is_pipeline_failure else "BackupLeaseLost"
                        ),
                    })
                    report(force=True)
                    if is_pipeline_failure:
                        exponent = min(failures - 1, 8)
                        delay = min(
                            failure_backoff,
                            max(idle_interval, idle_interval * (2 ** exponent)),
                        )
                    else:
                        delay = idle_interval
                else:
                    update_state(**{
                        "state": "RUNNING",
                        "process_healthy": True,
                        "last_cycle_status": status,
                        "consecutive_failures": 0,
                        "last_error_type": None,
                    })
                    report(force=previous_state != "RUNNING" or previous_status != status)
                    delay = idle_interval if status == "IDLE" else 0.1
            except Exception as exc:
                was_degraded = read_state("state") == "DEGRADED"
                update_state(**{
                    # The worker cycle failed, but this process is still alive
                    # and will retry. Stale health timestamps, not this flag,
                    # let the external supervisor detect a hung/dead process.
                    "state": "DEGRADED",
                    "process_healthy": True,
                    "consecutive_failures": int(read_state("consecutive_failures")) + 1,
                    "last_error_type": type(exc).__name__,
                })
                report(force=not was_degraded)
                failures = int(read_state("consecutive_failures"))
                exponent = min(failures - 1, 8)
                delay = min(failure_backoff, max(idle_interval, idle_interval * (2 ** exponent)))
            stop_event.wait(delay)
        update_state(state="STOPPED", process_healthy=False, cycle_in_progress=False)
        report(force=True)
    finally:
        stop_event.set()
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    return snapshot()
