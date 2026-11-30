"""Explicit backend selection for the tenant key/value repository.

Production PostgreSQL selection is fail-closed: an unavailable or incomplete
shared adapter must never cause a silent local SQLite fallback.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_storage import TenantAtomicListStorage


def build_tenant_storage(
    backend: str,
    sqlite_path: str | Path,
    *,
    shared_adapter: Any = None,
) -> Any:
    """Build the selected tenant store without cross-backend fallback."""
    if not isinstance(backend, str):
        raise TypeError("tenant storage backend must be a string")
    selected = backend.strip().lower()
    if selected == "sqlite":
        if shared_adapter is not None:
            raise RuntimeError("shared_adapter is only valid with postgresql backend")
        return SQLiteTenantStorage(sqlite_path)
    if selected != "postgresql":
        raise RuntimeError("tenant storage backend must be sqlite or postgresql")
    if shared_adapter is None:
        raise RuntimeError(
            "postgresql tenant storage requires a host-configured shared adapter"
        )
    if not isinstance(shared_adapter, TenantAtomicListStorage):
        raise RuntimeError(
            "postgresql tenant storage must implement every atomic list operation"
        )
    if getattr(shared_adapter, "ready_for_production", False) is not True:
        raise RuntimeError(
            "postgresql tenant storage is not production-ready; SQLite fallback is prohibited"
        )
    return shared_adapter
