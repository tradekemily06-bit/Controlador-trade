from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from finance.fiscal_schema import migrate_fiscal_schema
from finance.tenant_fiscal_store import TenantFiscalStoreFactory
from security.tenant_context import TenantContext


def _foreign_item(reference: str) -> dict[str, object]:
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).date().isoformat()
    return {
        "reference": reference,
        "original_amount": 125.50,
        "original_currency": "USD",
        "instrument": "ETF",
        "jurisdiction": "US",
        "occurred_on": today,
        "fx_rate": 5.42,
        "fx_date": today,
        "fx_source": "documento de teste",
        "fx_conversion_method": "PTAX_SELL",
    }


def test_tenant_fiscal_factory_separates_subject_databases_and_records(tmp_path):
    factory = TenantFiscalStoreFactory(tmp_path)
    alice_context = TenantContext(tenant_id="tenant-a", subject_id="alice")
    bob_context = TenantContext(tenant_id="tenant-a", subject_id="bob")

    alice = factory.get(alice_context)
    bob = factory.get(bob_context)

    assert alice.database_path != bob.database_path
    assert alice.owner_id != bob.owner_id
    assert "tenant-a" not in alice.database_path
    assert "alice" not in alice.database_path
    assert "bob" not in bob.database_path
    assert factory.get(alice_context) is alice

    alice.foreign_pending.add(alice.owner_id, _foreign_item("ALICE-ONLY"))
    assert [item["reference"] for item in alice.foreign_pending.list_pending(alice.owner_id)["items"]] == [
        "ALICE-ONLY"
    ]
    assert bob.foreign_pending.list_pending(bob.owner_id)["items"] == []


def test_remote_tenant_fiscal_factory_forbids_local_sqlite_fallback(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"
    with pytest.raises(RuntimeError, match="shared PostgreSQL storage; local SQLite fallback is forbidden"):
        TenantFiscalStoreFactory(runtime_dir, require_shared_storage=True)
    assert not runtime_dir.exists()


def test_tenant_fiscal_factory_validates_remote_storage_requirement_type(tmp_path):
    with pytest.raises(TypeError, match="require_shared_storage must be a boolean"):
        TenantFiscalStoreFactory(tmp_path, require_shared_storage="true")  # type: ignore[arg-type]


def test_tenant_fiscal_factory_requires_tenant_context_not_raw_ids(tmp_path):
    factory = TenantFiscalStoreFactory(tmp_path)
    with pytest.raises(TypeError, match="TenantContext confiável"):
        factory.get({"tenant_id": "tenant-a", "subject_id": "alice"})  # type: ignore[arg-type]


def test_tenant_fiscal_migration_rejects_nonopaque_owner_key(tmp_path):
    database = tmp_path / "must-not-be-created.sqlite3"
    with pytest.raises(ValueError, match="chave opaca confiável"):
        migrate_fiscal_schema(str(database), trusted_owner_id="tenant:alice")
    assert not database.exists()


def test_tenant_fiscal_store_isolates_ledger_and_domestic_queue(tmp_path):
    factory = TenantFiscalStoreFactory(tmp_path)
    alice_context = TenantContext("tenant-a", "alice")
    bob_context = TenantContext("tenant-a", "bob")
    alice = factory.get(alice_context)
    bob = factory.get(bob_context)
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).date().isoformat()

    alice.reserve.record_realized_result(
        alice.owner_id,
        {
            "category": "BR_DAY_TRADE",
            "realized_result_brl": 1000.0,
            "reference": "ALICE-LEDGER",
            "occurred_on": today,
        },
    )
    alice.domestic_pending.add(
        alice.owner_id,
        {
            "reference": "ALICE-DOMESTIC",
            "instrument": "FUTURES",
            "market_scope": "B3",
            "occurred_on": today,
        },
    )

    alice_summary = alice.reserve.summary(alice.owner_id)
    bob_summary = bob.reserve.summary(bob.owner_id)
    assert alice_summary["categories"]["BR_DAY_TRADE"]["entries"] == 1
    assert bob_summary["categories"]["BR_DAY_TRADE"]["entries"] == 0
    assert [
        item["reference"]
        for item in alice.domestic_pending.list_pending(alice.owner_id)["items"]
    ] == ["ALICE-DOMESTIC"]
    assert bob.domestic_pending.list_pending(bob.owner_id)["items"] == []


def test_tenant_fiscal_factory_readiness_does_not_claim_remote_or_production_ready(tmp_path):
    factory = TenantFiscalStoreFactory(tmp_path)
    status = factory.readiness()
    assert status["status"] == "LOCAL_TENANT_FISCAL_SHARDED_SQLITE_PRIMITIVE"
    assert status["tenant_context_required"] is True
    assert status["separate_database_per_tenant_and_subject"] is True
    assert status["remote_request_wiring"] == "NOT_ENABLED"
    assert status["production_durable"] is False
    assert status["backup_restore"] == "NOT_VERIFIED"
    assert status["remote_storage_attested"] is False
    assert status["production_ready"] is False
    assert status["execution_authorized"] is False



def test_remote_fiscal_factory_checks_durability_before_owner_binding(tmp_path):
    class Storage:
        fiscal_ready_for_production = False
        backup_restore_verified = False

        def __init__(self):
            self.schema_initialized = False
            self.owner_checks = []

        def initialize_schema(self):
            self.schema_initialized = True

        def connect(self):
            raise AssertionError("fiscal repositories must not be opened before durability")

        def is_fiscal_owner_current(self, owner_id):
            self.owner_checks.append(owner_id)
            return True

    storage = Storage()
    factory = TenantFiscalStoreFactory(tmp_path, storage=storage)
    assert storage.schema_initialized is True
    with pytest.raises(RuntimeError, match="durability and backup/restore"):
        factory.get(TenantContext("tenant-a", "alice"))
    assert storage.owner_checks == []


def test_remote_fiscal_factory_checks_exact_owner_binding_before_defaults(tmp_path):
    class Storage:
        fiscal_ready_for_production = True
        backup_restore_verified = True

        def __init__(self):
            self.owner_checks = []

        def initialize_schema(self):
            pass

        def connect(self):
            raise AssertionError("unbound owner must not initialize fiscal defaults")

        def is_fiscal_owner_current(self, owner_id):
            self.owner_checks.append(owner_id)
            return False

    storage = Storage()
    factory = TenantFiscalStoreFactory(tmp_path, storage=storage)
    context = TenantContext("tenant-a", "alice")
    with pytest.raises(PermissionError, match="no active fiscal owner binding"):
        factory.get(context)
    assert storage.owner_checks == [factory._owner_digest(context).join(("tenant:", ""))]
    assert factory._stores == {}


def test_remote_fiscal_readiness_does_not_infer_backup_restore_from_durability(tmp_path):
    class Storage:
        fiscal_ready_for_production = True
        backup_restore_verified = False

        def initialize_schema(self):
            pass

        def connect(self):
            raise AssertionError("readiness must not open fiscal data")

        def is_fiscal_owner_current(self, owner_id):
            return True

    factory = TenantFiscalStoreFactory(tmp_path, storage=Storage())
    status = factory.readiness()
    assert status["remote_request_wiring"] == "ENABLED_FAIL_CLOSED"
    assert status["production_durable"] is True
    assert status["backup_restore"] == "NOT_VERIFIED"
    assert status["remote_storage_attested"] is False
    assert status["production_ready"] is False
    assert factory.remote_storage_ready() is False



def test_shared_storage_injection_routes_all_three_fiscal_repositories(tmp_path):
    import sqlite3

    context = TenantContext("tenant-a", "alice")
    owner_id = f"tenant:{TenantFiscalStoreFactory._owner_digest(context)}"
    database = tmp_path / "shared-fiscal.sqlite3"
    migrate_fiscal_schema(str(database), trusted_owner_id=owner_id)
    # The domestic queue owns a separate schema initializer in the SQLite path.
    from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
    FiscalDomesticPendingQueue(str(database))

    class SharedStorage:
        fiscal_ready_for_production = True
        backup_restore_verified = True

        def initialize_schema(self):
            # The schema is pre-created above; runtime initialization is verification-only.
            return None

        def connect(self):
            connection = sqlite3.connect(database, timeout=10)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

        def is_fiscal_owner_current(self, candidate):
            return candidate == owner_id

    storage = SharedStorage()
    factory = TenantFiscalStoreFactory(tmp_path, storage=storage)
    repositories = factory.get(context)
    today = datetime.now(ZoneInfo("America/Sao_Paulo")).date().isoformat()

    repositories.reserve.record_realized_result(
        repositories.owner_id,
        {
            "category": "BR_DAY_TRADE",
            "realized_result_brl": 250.0,
            "reference": "SHARED-LEDGER",
            "occurred_on": today,
        },
    )
    repositories.foreign_pending.add(
        repositories.owner_id, _foreign_item("SHARED-FOREIGN")
    )
    repositories.domestic_pending.add(
        repositories.owner_id,
        {
            "reference": "SHARED-DOMESTIC",
            "instrument": "FUTURES",
            "market_scope": "B3",
            "occurred_on": today,
        },
    )

    assert repositories.database_path is None
    assert repositories.reserve.summary(repositories.owner_id)["categories"]["BR_DAY_TRADE"]["entries"] == 1
    assert [
        item["reference"]
        for item in repositories.foreign_pending.list_pending(repositories.owner_id)["items"]
    ] == ["SHARED-FOREIGN"]
    assert [
        item["reference"]
        for item in repositories.domestic_pending.list_pending(repositories.owner_id)["items"]
    ] == ["SHARED-DOMESTIC"]


def test_remote_tenant_fiscal_factory_rejects_unattested_storage(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"

    class LocalLikeStorage:
        def initialize_schema(self):
            raise AssertionError("unattested storage must be rejected before initialization")

        def connect(self):
            raise AssertionError("unattested storage must never be opened")

    with pytest.raises(RuntimeError, match="attested shared PostgreSQL adapter"):
        TenantFiscalStoreFactory(
            runtime_dir,
            storage=LocalLikeStorage(),
            require_shared_storage=True,
        )
    assert not runtime_dir.exists()


def test_remote_tenant_fiscal_factory_accepts_only_explicit_shared_database_adapter(tmp_path):
    class AttestedSharedStorage:
        shared_database = True

        def initialize_schema(self):
            self.initialized = True

        def connect(self):
            raise AssertionError("readiness gate must run before opening tenant data")

    storage = AttestedSharedStorage()
    factory = TenantFiscalStoreFactory(
        tmp_path,
        storage=storage,
        require_shared_storage=True,
    )
    assert storage.initialized is True
    assert factory.readiness()["storage_provider"] == "POSTGRESQL"
    assert factory.remote_storage_ready() is False
