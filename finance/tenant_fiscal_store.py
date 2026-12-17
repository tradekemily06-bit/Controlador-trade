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

    def __init__(
        self,
        runtime_dir: str | Path,
        *,
        storage: object | None = None,
        require_shared_storage: bool = False,
    ) -> None:
        if not isinstance(require_shared_storage, bool):
            raise TypeError("require_shared_storage must be a boolean")
        if require_shared_storage and storage is None:
            raise RuntimeError(
                "remote tenant fiscal runtime requires shared PostgreSQL storage; "
                "local SQLite fallback is forbidden"
            )
        self.require_shared_storage = require_shared_storage
        self.runtime_dir = Path(runtime_dir).expanduser().resolve()
        self.tenant_root = self.runtime_dir / "tenant-fiscal"
        if storage is not None and not all(
            callable(getattr(storage, name, None)) for name in ("initialize_schema", "connect")
        ):
            raise TypeError("tenant fiscal shared storage adapter is incomplete")
        if require_shared_storage and getattr(storage, "shared_database", False) is not True:
            raise RuntimeError(
                "remote tenant fiscal runtime requires an attested shared PostgreSQL adapter"
            )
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
        with self._lock:
            if self.storage is not None:
                if not self.remote_storage_ready():
                    raise RuntimeError(
                        "remote fiscal storage requires verified PostgreSQL durability and backup/restore attestation"
                    )
                owner_check = getattr(self.storage, "is_fiscal_owner_current", None)
                if not callable(owner_check) or owner_check(owner_id) is not True:
                    raise PermissionError(
                        "verified tenant/subject has no active fiscal owner binding"
                    )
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
                reserve=FiscalReserve(str(database), trusted_owner_id=owner_id),
                foreign_pending=FiscalPendingQueue(str(database)),
                domestic_pending=FiscalDomesticPendingQueue(str(database)),
            )
            self._stores[digest] = repositories
            return repositories


    def remote_storage_ready(self) -> bool:
        if self.storage is None:
            return False
        return (
            getattr(self.storage, "fiscal_ready_for_production", False) is True
            and getattr(self.storage, "backup_restore_verified", False) is True
            and callable(getattr(self.storage, "is_fiscal_owner_current", None))
        )

    def readiness(self) -> dict[str, object]:
        """Report technical capability separately from per-owner authorization."""
        durable = (
            getattr(self.storage, "fiscal_ready_for_production", False) is True
            if self.storage is not None else False
        )
        restored = (
            getattr(self.storage, "backup_restore_verified", False) is True
            if self.storage is not None else False
        )
        remote_capable = (
            self.storage is not None
            and callable(getattr(self.storage, "is_fiscal_owner_current", None))
        )
        return {
            "status": (
                "SHARED_POSTGRESQL_TENANT_FISCAL_STORAGE_INJECTED"
                if self.storage is not None
                else "LOCAL_TENANT_FISCAL_SHARDED_SQLITE_PRIMITIVE"
            ),
            "storage_provider": "POSTGRESQL" if self.storage is not None else "SQLITE",
            "tenant_context_required": True,
            "separate_database_per_tenant_and_subject": self.storage is None,
            "shared_database_owner_scope": "VERIFIED_ISSUER_TENANT_SUBJECT_BINDING" if self.storage is not None else None,
            "remote_request_wiring": (
                "ENABLED_FAIL_CLOSED"
                if remote_capable else "NOT_ENABLED"
            ),
            "production_durable": durable,
            "backup_restore": "VERIFIED" if restored else "NOT_VERIFIED",
            "remote_storage_attested": bool(durable and restored and remote_capable),
            # Global readiness cannot prove that any particular tenant has an
            # operator-provisioned owner binding; only a scoped request can.
            "production_ready": False,
            "execution_authorized": False,
        }
