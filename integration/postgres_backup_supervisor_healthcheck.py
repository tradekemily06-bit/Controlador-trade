"""Read-only verifier for trusted external PostgreSQL backup-worker supervision evidence.

The report must be written by a separately provisioned, trusted host agent.
This verifier does not start, stop, or restart services and never proves backup
or restore readiness.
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


class BackupSupervisorEvidenceError(RuntimeError):
    """Raised when external supervisor evidence is missing or untrustworthy."""


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BackupSupervisorEvidenceError(f"{field} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise BackupSupervisorEvidenceError(f"{field} must be a finite number")
    return result


def _proc_start_ticks(pid: int) -> int:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        closing = raw.rfind(")")
        if closing < 0:
            raise ValueError("malformed proc stat")
        ticks = int(raw[closing + 1 :].split()[19])
        if ticks <= 0:
            raise ValueError("invalid process start ticks")
        return ticks
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        raise BackupSupervisorEvidenceError(
            "supervised process identity cannot be read from /proc"
        ) from exc


def _read_trusted_report(path: Path, expected_owner_uid: int) -> Mapping[str, Any]:
    if isinstance(expected_owner_uid, bool) or not isinstance(expected_owner_uid, int) or expected_owner_uid < 0:
        raise ValueError("expected_owner_uid must be a non-negative integer")
    directory_fd = None
    file_fd = None
    try:
        # Open the final report directory without following a symlink. Its
        # ancestors must be provisioned as trusted deployment directories.
        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        directory_stat = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory_stat.st_mode):
            raise BackupSupervisorEvidenceError("supervisor report parent must be a directory")
        if directory_stat.st_uid != expected_owner_uid or directory_stat.st_mode & 0o022:
            raise BackupSupervisorEvidenceError("supervisor report directory ownership or permissions are unsafe")
        file_fd = os.open(
            path.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        file_stat = os.fstat(file_fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise BackupSupervisorEvidenceError("supervisor report must be a regular non-symlink file")
        if file_stat.st_uid != expected_owner_uid or file_stat.st_mode & 0o022:
            raise BackupSupervisorEvidenceError("supervisor report ownership or permissions are unsafe")
        with os.fdopen(file_fd, "rb", closefd=False) as stream:
            raw = stream.read(32 * 1024 + 1)
        if len(raw) > 32 * 1024:
            raise BackupSupervisorEvidenceError("supervisor report exceeds the size limit")
        report = json.loads(raw.decode("utf-8"))
    except BackupSupervisorEvidenceError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise BackupSupervisorEvidenceError("supervisor report path must not contain a final symlink") from exc
        raise BackupSupervisorEvidenceError("supervisor report is unavailable") from exc
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BackupSupervisorEvidenceError("supervisor report is not valid UTF-8 JSON") from exc
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if directory_fd is not None:
            os.close(directory_fd)
    if not isinstance(report, Mapping):
        raise BackupSupervisorEvidenceError("supervisor report must be a JSON object")
    return report


def verify_backup_supervisor_evidence(
    report_file: str | Path,
    *,
    expected_owner_uid: int,
    expected_unit: str,
    max_report_age_seconds: float = 30.0,
    max_restarts: int = 6,
    now_unix: float | None = None,
    process_start_time_probe: Callable[[int], int] = _proc_start_ticks,
) -> Mapping[str, Any]:
    """Verify systemd-style service evidence; no claim is made about backup readiness."""
    max_age = _number(max_report_age_seconds, "max_report_age_seconds")
    now = time.time() if now_unix is None else _number(now_unix, "now_unix")
    if max_age <= 0:
        raise ValueError("max_report_age_seconds must be positive")
    if isinstance(max_restarts, bool) or not isinstance(max_restarts, int) or max_restarts < 0:
        raise ValueError("max_restarts must be a non-negative integer")
    if not isinstance(expected_unit, str) or not expected_unit.strip() or len(expected_unit) > 256:
        raise ValueError("expected_unit must be a non-empty service identity")

    report = _read_trusted_report(Path(report_file), expected_owner_uid)
    if type(report.get("schema")) is not int or report.get("schema") != 1 or report.get("manager") != "systemd":
        raise BackupSupervisorEvidenceError("unsupported supervisor report schema or manager")
    if report.get("unit") != expected_unit:
        raise BackupSupervisorEvidenceError("supervisor report belongs to a different service unit")
    if report.get("active_state") != "active" or report.get("sub_state") != "running":
        raise BackupSupervisorEvidenceError("external supervisor does not report an active running service")
    if report.get("restart_policy") not in {"always", "on-failure"}:
        raise BackupSupervisorEvidenceError("service restart policy is not an approved recovery policy")
    restart_count = report.get("restart_count")
    if isinstance(restart_count, bool) or not isinstance(restart_count, int) or restart_count < 0:
        raise BackupSupervisorEvidenceError("supervisor restart count is invalid")
    if restart_count > max_restarts:
        raise BackupSupervisorEvidenceError("supervisor restart count exceeds the configured limit")
    observed = _number(report.get("observed_at_unix"), "observed_at_unix")
    age = now - observed
    if age < -5.0 or age > max_age:
        raise BackupSupervisorEvidenceError("supervisor report is stale or from the future")

    pid = report.get("main_pid")
    start_ticks = report.get("process_start_time_ticks")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise BackupSupervisorEvidenceError("supervisor main PID is invalid")
    if isinstance(start_ticks, bool) or not isinstance(start_ticks, int) or start_ticks <= 0:
        raise BackupSupervisorEvidenceError("supervisor process start identity is invalid")
    try:
        actual_ticks = process_start_time_probe(pid)
    except Exception as exc:
        raise BackupSupervisorEvidenceError("supervised process identity cannot be verified") from exc
    if isinstance(actual_ticks, bool) or not isinstance(actual_ticks, int) or actual_ticks != start_ticks:
        raise BackupSupervisorEvidenceError("supervisor PID was recycled or process identity changed")
    if report.get("watchdog_active") is not True:
        raise BackupSupervisorEvidenceError("external watchdog is not confirmed active")
    if report.get("lease_monitor_active") is not True:
        raise BackupSupervisorEvidenceError("database lease/heartbeat monitor is not confirmed active")
    healthcheck_exit = report.get("healthcheck_exit_code")
    if isinstance(healthcheck_exit, bool) or not isinstance(healthcheck_exit, int) or healthcheck_exit != 0:
        raise BackupSupervisorEvidenceError("external worker healthcheck did not pass")

    return {
        "worker_supervised": True,
        "supervision_verified": True,
        "supervisor": "systemd",
        "service_unit": expected_unit,
        "main_pid": pid,
        "restart_count": restart_count,
        "report_age_seconds": age,
        # Supervision evidence is deliberately not a database or restore proof.
        "database_connection": "NOT_VERIFIED",
        "persistence_ready": False,
        "backup_restore_proven": False,
        "backup_readiness": False,
        "production_claim_trusted": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify external backup-worker supervision evidence")
    parser.add_argument("--report-file", required=True)
    parser.add_argument("--expected-owner-uid", required=True, type=int)
    parser.add_argument("--expected-unit", required=True)
    parser.add_argument("--max-report-age-seconds", type=float, default=30.0)
    parser.add_argument("--max-restarts", type=int, default=6)
    args = parser.parse_args()
    try:
        result = verify_backup_supervisor_evidence(
            args.report_file,
            expected_owner_uid=args.expected_owner_uid,
            expected_unit=args.expected_unit,
            max_report_age_seconds=args.max_report_age_seconds,
            max_restarts=args.max_restarts,
        )
    except (BackupSupervisorEvidenceError, ValueError) as exc:
        print(json.dumps({"supervision_verified": False, "error": str(exc)}, separators=(",", ":")))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
