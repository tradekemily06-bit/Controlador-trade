"""Windows host adapter for the separately supervised tenant notification worker.

The deployment supplies a trusted factory via
CONTROLADOR_TENANT_NOTIFICATION_HOST_FACTORY=package.module:callable.
The factory must return only the owner-scoped worker dependencies. It must not
construct StandaloneRuntime or start the HTTP application/other workers.
No credentials, identity providers, database connections or tenant registry are
invented by this adapter.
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

from integration.tenant_notification_worker_service import run_tenant_notification_worker


_REQUIRED = ("owner_provider", "owner_validator", "outbox_factory", "sink")
_NUMERIC_LIMITS = {
    "poll_interval_seconds": (0.1, 60.0, 2.0),
    "batch_size": (1, 500, 50),
    "max_owners_per_cycle": (1, 5000, 500),
    "lease_seconds": (5.0, 3600.0, 60.0),
    "failure_backoff_max_seconds": (1.0, 3600.0, 300.0),
}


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


def _validated_dependencies(dependencies: Any) -> tuple[dict[str, Any], dict[str, float | int]]:
    """Reject partial or full-runtime compositions before starting a worker."""
    if not isinstance(dependencies, Mapping):
        raise RuntimeError("host factory must return a mapping of trusted worker dependencies")
    forbidden = {"runtime", "standalone_runtime", "application", "http_application"}
    if forbidden.intersection(dependencies):
        raise RuntimeError("worker factory must not return or wrap the full application runtime")
    missing = [name for name in _REQUIRED if name not in dependencies]
    if missing:
        raise RuntimeError("host factory omitted required worker dependencies: " + ",".join(missing))
    for name in ("owner_provider", "owner_validator", "outbox_factory"):
        if not callable(dependencies[name]):
            raise RuntimeError("host factory dependency must be callable: " + name)
    sink = dependencies["sink"]
    if not callable(getattr(sink, "deliver", None)):
        raise RuntimeError("host factory sink must implement deliver")
    options: dict[str, float | int] = {}
    for name, (minimum, maximum, default) in _NUMERIC_LIMITS.items():
        raw = dependencies.get(name, default)
        try:
            value = float(raw) if isinstance(default, float) else int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("invalid worker setting: " + name) from exc
        if isinstance(raw, bool) or not math.isfinite(float(value)) or not minimum <= value <= maximum:
            raise RuntimeError("worker setting outside safe bounds: " + name)
        options[name] = value
    if options["failure_backoff_max_seconds"] < options["poll_interval_seconds"]:
        raise RuntimeError(
            "failure_backoff_max_seconds must be at least poll_interval_seconds"
        )
    return dict(dependencies), options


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
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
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

    dependencies, options = _validated_dependencies(_load_factory(factory_spec)())

    def report(snapshot: Mapping[str, Any]) -> None:
        _write_health(health_path, snapshot)

    def stop_requested() -> bool:
        return stop_path.exists()

    result = run_tenant_notification_worker(
        owner_provider=dependencies["owner_provider"],
        owner_validator=dependencies["owner_validator"],
        outbox_factory=dependencies["outbox_factory"],
        sink=dependencies["sink"],
        poll_interval_seconds=options["poll_interval_seconds"],
        batch_size=options["batch_size"],
        max_owners_per_cycle=options["max_owners_per_cycle"],
        lease_seconds=options["lease_seconds"],
        failure_backoff_max_seconds=options["failure_backoff_max_seconds"],
        health_reporter=report,
        health_poll_interval_seconds=2.0,
        stop_requested=stop_requested,
    )
    _write_health(health_path, result)
    return 0 if result.get("state") == "STOPPED" and not result.get("health_reporter_error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
