"""Fail-closed guard for local SQLite and verified single-replica PostgreSQL runtime topology."""
from __future__ import annotations

import os


def validate_single_replica_sqlite_topology(
    environ: dict[str, str] | None = None,
    *,
    remote_access_required: bool = False,
    shared_storage_verified: bool = False,
) -> dict[str, object]:
    """Allow remote PostgreSQL only after the complete shared-storage gate passes.

    shared_storage_verified is a caller assertion: StandaloneRuntime may set
    it only after validate_multi_tenant_storage_gate returns successfully.
    This guard deliberately supports one remote runtime replica only. It does
    not claim multi-replica readiness or HA.
    """
    values = os.environ if environ is None else environ
    if not isinstance(remote_access_required, bool):
        raise TypeError("remote_access_required must be a boolean")
    if not isinstance(shared_storage_verified, bool):
        raise TypeError("shared_storage_verified must be a boolean")

    backend = str(values.get("CONTROLADOR_STORAGE_BACKEND", "sqlite")).strip().lower()
    raw = values.get("CONTROLADOR_EXPECTED_REPLICAS", "1")
    try:
        replicas = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("CONTROLADOR_EXPECTED_REPLICAS must be a positive integer") from exc
    if replicas < 1:
        raise RuntimeError("CONTROLADOR_EXPECTED_REPLICAS must be a positive integer")

    if remote_access_required:
        if backend in {"sqlite", "local_sqlite"}:
            raise RuntimeError(
                "remote access is blocked while the runtime topology is local SQLite; "
                "remote startup requires every runtime store, lease, worker and outbox "
                "to use verified shared durable adapters"
            )
        if backend != "postgresql":
            raise RuntimeError(
                "remote access requires CONTROLADOR_STORAGE_BACKEND=postgresql; "
                "other shared backends are not implemented"
            )
        if not shared_storage_verified:
            raise RuntimeError(
                "remote PostgreSQL topology requires successful tenant storage and "
                "signed backup/restore attestation before startup"
            )
        if replicas != 1:
            raise RuntimeError(
                "remote PostgreSQL currently supports exactly one runtime replica; "
                "multi-replica leases, worker failover and HA are not yet verified"
            )
        return {
            "deployment_topology": "SINGLE_REPLICA_SHARED_POSTGRES",
            "storage_backend": "POSTGRESQL",
            "expected_replicas": replicas,
            "multi_replica_ready": False,
            "execution_authorized": False,
        }

    if backend not in {"sqlite", "local_sqlite"}:
        raise RuntimeError(
            "unsupported CONTROLADOR_STORAGE_BACKEND: shared PostgreSQL is accepted "
            "only in remote mode after the complete tenant storage gate"
        )
    if replicas > 1:
        raise RuntimeError(
            "multi-replica startup is blocked: this runtime still uses local SQLite; "
            "configure a shared transactional database, distributed leases, shared "
            "notification outbox and durable KMS-backed OAuth storage first"
        )
    return {
        "deployment_topology": "SINGLE_HOST_SINGLE_RUNTIME",
        "storage_backend": "LOCAL_SQLITE",
        "expected_replicas": replicas,
        "multi_replica_ready": False,
        "execution_authorized": False,
    }
