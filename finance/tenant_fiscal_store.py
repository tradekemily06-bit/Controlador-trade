"""Per-tenant fiscal repositories with local SQLite or injected shared storage.

Remote request access remains fail-closed until backup/restore and deployment
controls are independently validated.
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path

from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
from finance.fiscal_pending_queue import FiscalPendingQueue
from finance.fiscal_reserve import FiscalReserve
from finance.fiscal_schema import migrate_fiscal_schema
from security.tenant_context import TenantContext


_TENANT_FISCAL_DOMAIN = b"controlador-trading:tenant-fiscal-owner:v1:"


@dataclass(frozen=True)
class TenantFiscalRepositories:
    """Repositories and opaque owner key belonging to one verified subject."""

    owner_id: str
    database_path: str | None
    reserve: FiscalReserve
    foreign_pending: FiscalPendingQueue
    domestic_pending: FiscalDomesticPendingQueue


class TenantFiscalStoreFactory:
    """Resolve one separate local fiscal database from a trusted TenantContext."""

    def __init__(self, runtime_dir: str | Path, *, storage: object | None = None) -> None:
        self.runtime_dir = Path(runtime_dir).expanduser().resolve()
        self.tenant_root = self.runtime_dir / "tenant-fiscal"
        if storage is not None and not all(
            callable(getattr(storage, name, None)) for name in ("initialize_schema", "connect")
        ):
            raise TypeError("tenant fiscal shared storage adapter is incomplete")
        self.storage = storage
        if self.storage is not None:
            self.storage.initialize_schema()
        self._lock = threading.RLock()
        self._stores: dict[str, TenantFiscalRepositories] = {}

    @staticmethod
    def _owner_digest(context: TenantContext) -> str:
        if not isinstance(context, TenantContext):
            raise TypeError("TenantContext confiável é obrigatório")
        material = context.key.encode("utf-8")
        return hashlib.sha256(_TENANT_FISCAL_DOMAIN + material).hexdigest()

    def get(self, context: TenantContext) -> TenantFiscalRepositories:
        """Return repositories isolated by tenant AND subject.

        The context must originate from the server's verified identity boundary;
        this class never accepts tenant/subject strings separately.
        """
        digest = self._owner_digest(context)
        owner_id = f"tenant:{digest}"
        if self.storage is not None:
            ensure_binding = getattr(self.storage, "ensure_fiscal_owner_binding", None)
            if not callable(ensure_binding):
                raise RuntimeError("shared fiscal storage must provide a verified owner-binding operation")
            bound_owner = ensure_binding(context)
            if bound_owner != owner_id:
                raise RuntimeError("PostgreSQL fiscal owner binding does not match the verified tenant context")
        with self._lock:
            cached = self._stores.get(digest)
            if cached is not None:
                return cached

            if self.storage is not None:
                reserve = FiscalReserve(storage=self.storage)
                reserve.initialize_owner_defaults(owner_id)
                repositories = TenantFiscalRepositories(
                    owner_id=owner_id,
                    database_path=None,
                    reserve=reserve,
                    foreign_pending=FiscalPendingQueue(storage=self.storage),
                    domestic_pending=FiscalDomesticPendingQueue(storage=self.storage),
                )
                self._stores[digest] = repositories
                return repositories

            self.tenant_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.tenant_root.is_symlink():
                raise RuntimeError("diretório fiscal tenant não pode ser link simbólico")

            shard = self.tenant_root / digest[:2]
            shard.mkdir(mode=0o700, exist_ok=True)
            if shard.is_symlink():
                raise RuntimeError("partição fiscal tenant não pode ser link simbólico")

            database = shard / f"{digest}.sqlite3"
            if database.is_symlink():
                raise RuntimeError("arquivo fiscal tenant não pode ser link simbólico")
            if not database.resolve().is_relative_to(self.tenant_root.resolve()):
                raise RuntimeError("caminho fiscal tenant fora do diretório autorizado")

            migrate_fiscal_schema(str(database), trusted_owner_id=owner_id)
            repositories = TenantFiscalRepositories(
                owner_id=owner_id,
                database_path=str(database),
                reserve=FiscalReserve(str(database)),
                foreign_pending=FiscalPendingQueue(str(database)),
                domestic_pending=FiscalDomesticPendingQueue(str(database)),
            )
            self._stores[digest] = repositories
            return repositories


    def readiness(self) -> dict[str, object]:
        """Describe the selected tenant fiscal store without overstating readiness."""
        return {
            "status": (
                "SHARED_POSTGRESQL_TENANT_FISCAL_STORAGE_INJECTED"
                if self.storage is not None
                else "LOCAL_TENANT_FISCAL_SHARDED_SQLITE_PRIMITIVE"
            ),
            "storage_provider": "POSTGRESQL" if self.storage is not None else "SQLITE",
            "tenant_context_required": True,
            "separate_database_per_tenant_and_subject": self.storage is None,
            "shared_database_owner_scope": "OPAQUE_TENANT_AND_SUBJECT_DIGEST" if self.storage is not None else None,
            "remote_request_wiring": "NOT_ENABLED",
            "production_durable": False,
            "backup_restore": "NOT_VERIFIED",
            "production_ready": False,
            "execution_authorized": False,
        }
