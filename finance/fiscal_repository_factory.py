"""Explicit selection of local SQLite or shared PostgreSQL fiscal repositories.

PostgreSQL is host-injected and fail-closed. This factory never applies DDL,
copies SQLite data, or silently falls back between backends.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
from finance.fiscal_identity import configured_fiscal_owner_id
from finance.fiscal_pending_queue import FiscalPendingQueue
from finance.fiscal_reserve import FiscalReserve
from finance.fiscal_schema import migrate_fiscal_schema
from finance.postgres_fiscal_repositories import (
    PostgresFiscalDomesticPendingQueue,
    PostgresFiscalPendingQueue,
    PostgresFiscalReserve,
)


@dataclass(frozen=True)
class FiscalRepositories:
    owner_id: str
    backend: str
    reserve: Any
    foreign_pending: Any
    domestic_pending: Any


def build_fiscal_repositories(
    backend: str,
    sqlite_path: str | Path,
    *,
    connection_factory: Any = None,
) -> FiscalRepositories:
    """Build all fiscal repositories using exactly the selected backend."""
    if not isinstance(backend, str):
        raise TypeError("fiscal backend deve ser texto")
    selected = backend.strip().lower()
    if selected == "sqlite":
        if connection_factory is not None:
            raise RuntimeError("connection_factory não pode ser fornecida com backend SQLite")
        database = str(sqlite_path)
        owner_id = migrate_fiscal_schema(database)
        return FiscalRepositories(
            owner_id=owner_id,
            backend="sqlite",
            reserve=FiscalReserve(database),
            foreign_pending=FiscalPendingQueue(database),
            domestic_pending=FiscalDomesticPendingQueue(database),
        )
    if selected != "postgresql":
        raise RuntimeError("fiscal backend deve ser sqlite ou postgresql")
    if connection_factory is None:
        raise RuntimeError(
            "PostgreSQL fiscal exige connection_factory compartilhada injetada pelo host"
        )
    owner_id = configured_fiscal_owner_id()
    repositories = (
        PostgresFiscalReserve(connection_factory),
        PostgresFiscalPendingQueue(connection_factory),
        PostgresFiscalDomesticPendingQueue(connection_factory),
    )
    # Every adapter independently verifies the schema and RLS boundary.
    for repository in repositories:
        repository.initialize_schema()
    return FiscalRepositories(
        owner_id=owner_id,
        backend="postgresql",
        reserve=repositories[0],
        foreign_pending=repositories[1],
        domestic_pending=repositories[2],
    )
