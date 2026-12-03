"""Windows host adapter for the separately supervised tenant notification worker.

The deployment supplies a trusted factory via
CONTROLADOR_TENANT_NOTIFICATION_HOST_FACTORY=package.module:callable.
The factory must return owner_provider, owner_validator, outbox_factory and sink.
No credentials, identity providers, database connections or tenant registry are
invented by this adapter.
"""
from __future__ import annotations

import importlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

from integration.tenant_notification_worker_service import run_tenant_notification_worker


_REQUIRED = ("owner_provider", "owner_validator", "outbox_factory", "sink")


def _load_factory(spec: str):
    if not isinstance(spec, str) or ":" not in spec:
        raise RuntimeError("host factory must use module.path:callable syntax")
    module_name, attribute = spec.split(":", 1)
    if not module_name or not attribute or any(not part.isidentifier() for part in module_name.split(".")) or not attribute.isidentifier():
        raise RuntimeError("host factory reference is malformed")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise RuntimeError("host factory callable is unavailable")
    return factory


def _write_health(path: Path, snapshot: Mapping[str, Any]) -> None:
    """Atomically publish a minimal, secret-free health record for the OS monitor."""
    payload = {
        "schema": 1,
        "pid": os.getpid(),
        "observed_at_unix": time.time(),
        "state": str(snapshot.get("state", "UNKNOWN")),
        "healthy": snapshot.get("healthy") is True,
        "running": snapshot.get("running") is True,
        "consecutive_failures": int(snapshot.get("consecutive_failures", 0)),
        "last_cycle_age_seconds": snapshot.get("last_cycle_age_seconds"),
        "stale_after_seconds": snapshot.get("stale_after_seconds"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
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
    factory_spec = os.environ.get("CONTROLADOR_TENANT_NOTIFICATION_HOST_FACTORY", "")
    health_file = os.environ.get("CONTROLADOR_TENANT_NOTIFICATION_HEALTH_FILE", "")
    stop_file = os.environ.get("CONTROLADOR_TENANT_NOTIFICATION_STOP_FILE", "")
    if not health_file or not Path(health_file).is_absolute():
        raise RuntimeError("an absolute health-file path is required")
    if not stop_file or not Path(stop_file).is_absolute():
        raise RuntimeError("an absolute stop-file path is required")

    health_path = Path(health_file)
    stop_path = Path(stop_file)
    _write_health(health_path, {"state": "STARTING", "healthy": False, "running": False})
    stop_path.unlink(missing_ok=True)

    dependencies = _load_factory(factory_spec)()
    if not isinstance(dependencies, Mapping):
        raise RuntimeError("host factory must return a mapping of trusted dependencies")
    missing = [name for name in _REQUIRED if name not in dependencies]
    if missing:
        raise RuntimeError("host factory omitted required worker dependencies: " + ",".join(missing))

    def report(snapshot: Mapping[str, Any]) -> None:
        _write_health(health_path, snapshot)

    def stop_requested() -> bool:
        return stop_path.exists()

    result = run_tenant_notification_worker(
        owner_provider=dependencies["owner_provider"],
        owner_validator=dependencies["owner_validator"],
        outbox_factory=dependencies["outbox_factory"],
        sink=dependencies["sink"],
        poll_interval_seconds=float(dependencies.get("poll_interval_seconds", 2.0)),
        batch_size=int(dependencies.get("batch_size", 50)),
        max_owners_per_cycle=int(dependencies.get("max_owners_per_cycle", 500)),
        lease_seconds=float(dependencies.get("lease_seconds", 60.0)),
        failure_backoff_max_seconds=float(dependencies.get("failure_backoff_max_seconds", 300.0)),
        health_reporter=report,
        health_poll_interval_seconds=2.0,
        stop_requested=stop_requested,
    )
    _write_health(health_path, result)
    return 0 if result.get("state") == "STOPPED" and not result.get("health_reporter_error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
