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
import tempfile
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


def _write_health(path: Path, snapshot: Mapping[str, Any]) -> None:
    if path.is_symlink() or not path.parent.is_dir() or path.parent.is_symlink():
        raise RuntimeError("backup worker health path must be a regular file in a pre-provisioned directory")
    payload = {
        "schema": 1,
        "pid": os.getpid(),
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
    descriptor, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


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
