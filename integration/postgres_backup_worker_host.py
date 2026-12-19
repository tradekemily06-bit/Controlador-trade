"""Deployment bridge for an independently supervised PostgreSQL backup worker.

A trusted deployment-owned factory injects the configured worker and its
restricted PostgreSQL/S3/KMS dependencies. This bridge never constructs the
HTTP runtime, chooses providers, provisions resources, or reads credentials.
"""
from __future__ import annotations

import importlib
import json
import math
import os
import secrets
import stat
import time
from pathlib import Path
from typing import Any, Mapping

from integration.postgres_backup_worker import PostgresBackupWorker
from integration.postgres_backup_worker_service import run_postgres_backup_worker_service


def _load_factory(spec: str):
    if not isinstance(spec, str) or ":" not in spec:
        raise RuntimeError("backup worker host factory must use module.path:callable syntax")
    module_name, attribute = spec.split(":", 1)
    if (
        not module_name
        or not attribute
        or any(not part.isidentifier() for part in module_name.split("."))
        or not attribute.isidentifier()
    ):
        raise RuntimeError("backup worker host factory reference is malformed")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise RuntimeError("backup worker host factory callable is unavailable")
    return factory


def _validated_dependencies(value: Any) -> tuple[PostgresBackupWorker, dict[str, float]]:
    if not isinstance(value, Mapping):
        raise RuntimeError("backup worker factory must return a mapping")
    forbidden = {"runtime", "standalone_runtime", "application", "http_application"}
    if forbidden.intersection(value):
        raise RuntimeError("backup worker factory must not construct or wrap the HTTP runtime")
    worker = value.get("worker")
    if not isinstance(worker, PostgresBackupWorker):
        raise RuntimeError("backup worker factory must return a configured PostgresBackupWorker")
    options: dict[str, float] = {}
    bounds = {
        "idle_interval_seconds": (0.1, 300.0, 5.0),
        "failure_backoff_max_seconds": (1.0, 3600.0, 300.0),
    }
    for name, (minimum, maximum, default) in bounds.items():
        raw = value.get(name, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise RuntimeError("invalid backup worker process setting: " + name)
        number = float(raw)
        if not math.isfinite(number) or not minimum <= number <= maximum:
            raise RuntimeError("backup worker process setting outside safe bounds: " + name)
        options[name] = number
    if options["failure_backoff_max_seconds"] < options["idle_interval_seconds"]:
        raise RuntimeError("backup worker failure backoff must be at least the idle interval")
    return worker, options


def _process_start_time_ticks(pid: int) -> int:
    """Read Linux process start ticks, distinguishing a live PID from PID reuse."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        closing = raw.rfind(")")
        if closing < 0:
            raise ValueError("malformed proc stat")
        fields = raw[closing + 1 :].split()
        # The suffix starts at field 3 (state); starttime is field 22.
        value = int(fields[19])
        if value <= 0:
            raise ValueError("invalid process start time")
        return value
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        raise RuntimeError("Linux process start identity is unavailable") from exc


def _write_health(path: Path, snapshot: Mapping[str, Any]) -> None:
    if not path.name or path.name in {".", ".."} or os.sep in path.name:
        raise RuntimeError("backup worker health path must name a file in a pre-provisioned directory")
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise RuntimeError("backup worker health publication requires no-follow directory file descriptors")
    directory_fd = None
    temporary_name = None
    try:
        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
        if not stat.S_ISDIR(os.fstat(directory_fd).st_mode):
            raise RuntimeError("backup worker health parent must be a real directory")
        try:
            existing = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise RuntimeError("backup worker health target must be a regular non-symlink file")

        payload = {
            "schema": 1,
            "pid": os.getpid(),
            "process_start_time_ticks": _process_start_time_ticks(os.getpid()),
            "observed_at_unix": time.time(),
            "state": str(snapshot.get("state", "UNKNOWN")),
            "process_healthy": snapshot.get("process_healthy") is True,
            "backup_readiness": False,
            "last_cycle_status": snapshot.get("last_cycle_status"),
            "last_cycle_age_seconds": snapshot.get("last_cycle_age_seconds"),
            "cycle_in_progress": snapshot.get("cycle_in_progress") is True,
            "cycle_started_at_unix": snapshot.get("cycle_started_at_unix"),
            "consecutive_failures": int(snapshot.get("consecutive_failures", 0)),
            "last_error_type": snapshot.get("last_error_type"),
        }
        temporary_name = "." + path.name + "." + secrets.token_hex(16) + ".tmp"
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
                json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise
        os.replace(
            temporary_name,
            path.name,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        temporary_name = None
        os.fsync(directory_fd)
    finally:
        if directory_fd is not None:
            if temporary_name is not None:
                try:
                    os.unlink(temporary_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
            os.close(directory_fd)


def main() -> int:
    factory_spec = os.environ.get("CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY", "")
    health_file = os.environ.get("CONTROLADOR_POSTGRES_BACKUP_WORKER_HEALTH_FILE", "")
    if not health_file or not Path(health_file).is_absolute():
        raise RuntimeError("an absolute PostgreSQL backup worker health-file path is required")
    health_path = Path(health_file)
    _write_health(
        health_path,
        {"state": "STARTING", "process_healthy": False, "backup_readiness": False},
    )
    try:
        if not factory_spec:
            raise RuntimeError("trusted PostgreSQL backup worker host factory is required")
        worker, options = _validated_dependencies(_load_factory(factory_spec)())
        result = run_postgres_backup_worker_service(
            worker,
            idle_interval_seconds=options["idle_interval_seconds"],
            failure_backoff_max_seconds=options["failure_backoff_max_seconds"],
            health_reporter=lambda snapshot: _write_health(health_path, snapshot),
        )
        _write_health(health_path, result)
        return 0 if result.get("state") == "STOPPED" else 1
    except Exception as exc:
        _write_health(
            health_path,
            {
                "state": "FAILED",
                "process_healthy": False,
                "backup_readiness": False,
                "last_error_type": type(exc).__name__,
            },
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
