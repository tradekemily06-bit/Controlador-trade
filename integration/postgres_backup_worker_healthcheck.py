"""Read-only liveness probe for the separately hosted PostgreSQL backup worker.

Intended for an external supervisor/monitor. It never starts, stops, or
restarts the worker and never claims backup readiness.
"""
from __future__ import annotations

import argparse
import errno
import json
import math
import os
import stat
import time
from pathlib import Path
from typing import Any, Callable, Mapping


class BackupWorkerHealthError(RuntimeError):
    """Raised when the worker health report is missing, stale, or unsafe."""


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BackupWorkerHealthError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise BackupWorkerHealthError(f"{name} must be a finite number")
    return number


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        # The process exists but is owned by another service identity.
        return True
    except OSError:
        return False


def _process_start_time_ticks(pid: int) -> int:
    """Return Linux /proc start ticks so a recycled PID cannot satisfy liveness."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        closing = raw.rfind(")")
        if closing < 0:
            raise ValueError("malformed proc stat")
        fields = raw[closing + 1 :].split()
        value = int(fields[19])
        if value <= 0:
            raise ValueError("invalid process start time")
        return value
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        raise BackupWorkerHealthError(
            "worker process start identity is unavailable"
        ) from exc


def verify_backup_worker_health(
    health_file: str | Path,
    *,
    max_report_age_seconds: float = 30.0,
    max_cycle_duration_seconds: float = 7200.0,
    now_unix: float | None = None,
    process_probe: Callable[[int], bool] = _pid_is_alive,
    process_start_time_probe: Callable[[int], int] = _process_start_time_ticks,
) -> Mapping[str, Any]:
    """Validate process liveness and heartbeat freshness, not backup readiness."""
    max_age = _finite_number(max_report_age_seconds, "max_report_age_seconds")
    max_cycle = _finite_number(max_cycle_duration_seconds, "max_cycle_duration_seconds")
    now = time.time() if now_unix is None else _finite_number(now_unix, "now_unix")
    if max_age <= 0 or max_cycle <= 0:
        raise ValueError("health age and maximum cycle duration must be positive")

    path = Path(health_file)
    descriptor = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise BackupWorkerHealthError("worker health file must be a regular, non-symlink file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            payload = stream.read(64 * 1024 + 1)
        if len(payload) > 64 * 1024:
            raise BackupWorkerHealthError("worker health report exceeds the size limit")
        report = json.loads(payload.decode("utf-8"))
    except BackupWorkerHealthError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise BackupWorkerHealthError(
                "worker health file must be a regular, non-symlink file"
            ) from exc
        raise BackupWorkerHealthError("worker health file is unreadable or invalid JSON") from exc
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BackupWorkerHealthError("worker health file is unreadable or invalid JSON") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if not isinstance(report, Mapping) or report.get("schema") != 1:
        raise BackupWorkerHealthError("unsupported worker health report schema")

    pid = report.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise BackupWorkerHealthError("worker health report has an invalid PID")
    observed_at = _finite_number(report.get("observed_at_unix"), "observed_at_unix")
    age = now - observed_at
    if age < -5.0 or age > max_age:
        raise BackupWorkerHealthError("worker health report is stale or from the future")
    if report.get("state") not in {"RUNNING", "DEGRADED"}:
        raise BackupWorkerHealthError("worker process is not in a running state")
    if report.get("process_healthy") is not True:
        raise BackupWorkerHealthError("worker process does not report healthy liveness")
    if report.get("backup_readiness") is not False:
        raise BackupWorkerHealthError("worker must not self-assert backup readiness")
    if process_probe(pid) is not True:
        raise BackupWorkerHealthError("worker PID is not alive or cannot be verified")
    reported_start = report.get("process_start_time_ticks")
    if (
        isinstance(reported_start, bool)
        or not isinstance(reported_start, int)
        or reported_start <= 0
    ):
        raise BackupWorkerHealthError("worker process start identity is missing or invalid")
    try:
        actual_start = process_start_time_probe(pid)
    except Exception as exc:
        raise BackupWorkerHealthError(
            "worker process start identity cannot be verified"
        ) from exc
    if (
        isinstance(actual_start, bool)
        or not isinstance(actual_start, int)
        or actual_start != reported_start
    ):
        raise BackupWorkerHealthError(
            "worker PID was recycled or its process identity changed"
        )

    if report.get("cycle_in_progress") is True:
        cycle_started = _finite_number(
            report.get("cycle_started_at_unix"), "cycle_started_at_unix"
        )
        cycle_age = now - cycle_started
        if cycle_age < -5.0 or cycle_age > max_cycle:
            raise BackupWorkerHealthError("backup cycle exceeded its maximum allowed duration")
    elif report.get("cycle_in_progress") is not False:
        raise BackupWorkerHealthError("worker health report has invalid cycle state")

    return {
        "healthy": True,
        "pid": pid,
        "state": report["state"],
        "report_age_seconds": age,
        "cycle_in_progress": report["cycle_in_progress"],
        "process_liveness": "VERIFIED",
        # Keep four independent operational claims separate. This local probe
        # cannot infer any of them from a fresh heartbeat or a live PID.
        "worker_supervised": False,
        "database_connection": "NOT_VERIFIED",
        "persistence_ready": False,
        "backup_restore_proven": False,
        "supervision_verified": False,
        "backup_readiness": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Check PostgreSQL backup worker liveness")
    parser.add_argument("--health-file", required=True)
    parser.add_argument("--max-report-age-seconds", type=float, default=30.0)
    parser.add_argument("--max-cycle-duration-seconds", type=float, default=7200.0)
    args = parser.parse_args()
    try:
        result = verify_backup_worker_health(
            args.health_file,
            max_report_age_seconds=args.max_report_age_seconds,
            max_cycle_duration_seconds=args.max_cycle_duration_seconds,
        )
    except (BackupWorkerHealthError, ValueError) as exc:
        print(json.dumps({"healthy": False, "error": str(exc)}, separators=(",", ":")))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
