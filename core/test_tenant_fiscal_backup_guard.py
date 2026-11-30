from __future__ import annotations

import tempfile
from pathlib import Path

from core.tenant_fiscal_backup import TenantFiscalBackupService


class _StoreFactory:
    def __init__(self, root: Path):
        self.runtime_dir = root / "runtime"
        self.tenant_root = self.runtime_dir / "tenant-fiscal"
        self.storage = None


def test_backup_scheduler_fails_closed_when_shared_postgres_has_no_native_backup_provider():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        factory = _StoreFactory(root)
        service = TenantFiscalBackupService(
            factory,
            root / "backups",
            shared_postgres_connection_factory=object(),
        )
        result = service.backup_all_managed_shards()
        assert result["status"] == "BACKUP_PROVIDER_REQUIRED"
        assert result["reason"] == "SHARED_POSTGRESQL_REQUIRES_NATIVE_DATABASE_BACKUP"
        assert result["execution_authorized"] is False


def test_tenant_fiscal_backup_reports_delegation_when_native_postgres_backup_is_configured():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        factory = _StoreFactory(root)
        service = TenantFiscalBackupService(
            factory,
            root / "backups",
            shared_postgres_connection_factory=object(),
            shared_postgres_backup_service=object(),
        )
        result = service.backup_all_managed_shards()
        assert result["status"] == "SHARED_POSTGRES_BACKUP_DELEGATED"
