from __future__ import annotations

import sqlite3

import pytest

from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
from finance.fiscal_identity import configured_fiscal_owner_id
from finance.fiscal_migration import (
    FiscalSnapshotError,
    export_fiscal_database,
    export_tenant_fiscal_shards,
    export_fiscal_sources,
    import_fiscal_snapshot,
)
from finance.fiscal_pending_queue import FiscalPendingQueue
from finance.fiscal_reserve import FiscalReserve
from finance.fiscal_schema import migrate_fiscal_schema


def _create_fiscal_database(path, owner_id: str) -> tuple[FiscalReserve, FiscalPendingQueue, FiscalDomesticPendingQueue]:
    if owner_id.startswith("tenant:"):
        migrate_fiscal_schema(str(path), trusted_owner_id=owner_id)
    else:
        migrate_fiscal_schema(str(path))
    return (
        FiscalReserve(str(path)),
        FiscalPendingQueue(str(path)),
        FiscalDomesticPendingQueue(str(path)),
    )


def test_export_fiscal_database_creates_deterministic_owner_scoped_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "fiscal-export-test")
    owner_id = configured_fiscal_owner_id()
    database = tmp_path / "fiscal.sqlite3"
    reserve, foreign, domestic = _create_fiscal_database(database, owner_id)

    reserve.update_rate(owner_id, "BR_DAY_TRADE", 20)
    reserve.record_realized_result(
        owner_id,
        {"category": "BR_DAY_TRADE", "realized_result_brl": 500,
         "reference": "export-reserve-1", "occurred_on": "2026-11-30"},
    )
    foreign.add(
        owner_id,
        {"reference": "export-foreign-1", "original_amount": 100,
         "original_currency": "USD", "instrument": "ETF", "jurisdiction": "US",
         "occurred_on": "2026-11-30"},
    )
    domestic.add(
        owner_id,
        {"reference": "export-domestic-1", "instrument": "WIN",
         "occurred_on": "2026-11-30"},
    )

    first = export_fiscal_database(database, expected_owner_id=owner_id)
    second = export_fiscal_database(database, expected_owner_id=owner_id)

    assert first["snapshot_sha256"] == second["snapshot_sha256"]
    assert first["owner_id"] == owner_id
    assert first["tables"]["fiscal_reserve_entries"]["row_count"] == 1
    assert first["tables"]["fiscal_reserve_pending_foreign"]["row_count"] == 1
    assert first["tables"]["fiscal_reserve_pending_domestic"]["row_count"] == 1
    assert first["tables"]["fiscal_pending_reviews"]["row_count"] == 0
    assert first["tables"]["fiscal_domestic_pending_reviews"]["row_count"] == 0

    with pytest.raises(FiscalSnapshotError, match="diverge"):
        export_fiscal_database(database, expected_owner_id="single:" + ("0" * 64))


def test_export_refuses_database_with_multiple_owners(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "fiscal-export-multi-owner")
    owner_id = configured_fiscal_owner_id()
    database = tmp_path / "fiscal.sqlite3"
    reserve, _, _ = _create_fiscal_database(database, owner_id)
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO fiscal_reserve_settings(owner_id, category, rate, rate_source) "
            "VALUES (?, 'BR_DAY_TRADE', 15, 'USER_CONFIGURED')",
            ("tenant:" + ("c" * 64),),
        )
    with pytest.raises(FiscalSnapshotError, match="múltiplos proprietários"):
        export_fiscal_database(database)


def test_export_tenant_shards_uses_database_owner_not_filename(tmp_path) -> None:
    digest = "a" * 64
    owner_id = "tenant:" + ("b" * 64)
    shard = tmp_path / "tenant-fiscal" / digest[:2]
    shard.mkdir(parents=True)
    database = shard / f"{digest}.sqlite3"
    _create_fiscal_database(database, owner_id)

    snapshots = export_tenant_fiscal_shards(tmp_path / "tenant-fiscal")

    assert len(snapshots) == 1
    assert snapshots[0]["owner_id"] == owner_id
    assert snapshots[0]["source_kind"] == "tenant_shard"


def test_export_refuses_symlink_source(tmp_path) -> None:
    actual = tmp_path / "actual.sqlite3"
    actual.touch()
    link = tmp_path / "linked.sqlite3"
    link.symlink_to(actual)
    with pytest.raises(FiscalSnapshotError, match="link simbólico"):
        export_fiscal_database(link)

def test_import_refuses_tampered_snapshot_before_opening_destination(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "fiscal-export-tamper-test")
    owner_id = configured_fiscal_owner_id()
    database = tmp_path / "fiscal.sqlite3"
    reserve, _, _ = _create_fiscal_database(database, owner_id)
    reserve.update_rate(owner_id, "BR_DAY_TRADE", 20)
    reserve.record_realized_result(
        owner_id,
        {"category": "BR_DAY_TRADE", "realized_result_brl": 100,
         "reference": "tamper-source-1", "occurred_on": "2026-11-30"},
    )
    snapshot = export_fiscal_database(database, expected_owner_id=owner_id)
    snapshot["tables"]["fiscal_reserve_entries"]["rows"][0]["notes"] = "altered"

    def must_not_connect():
        raise AssertionError("snapshot inválido não pode abrir conexão de destino")

    must_not_connect.shared_database = True
    must_not_connect.production_durable = True
    with pytest.raises(FiscalSnapshotError, match="hash de conteúdo"):
        import_fiscal_snapshot(snapshot, connection_factory=must_not_connect)

def test_export_fiscal_sources_builds_complete_cross_database_owner_manifest(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "fiscal-global-manifest-test")
    shared_owner = configured_fiscal_owner_id()
    shared_database = tmp_path / "fiscal-reserve.sqlite3"
    _create_fiscal_database(shared_database, shared_owner)

    tenant_root = tmp_path / "tenant-fiscal"
    digest = "e" * 64
    shard = tenant_root / digest[:2]
    shard.mkdir(parents=True)
    tenant_database = shard / f"{digest}.sqlite3"
    tenant_owner = "tenant:" + ("f" * 64)
    _create_fiscal_database(tenant_database, tenant_owner)

    manifest = export_fiscal_sources(shared_database, tenant_root)

    assert manifest["source_count"] == 2
    assert {item["owner_id"] for item in manifest["owners"]} == {
        shared_owner, tenant_owner
    }
    assert len(manifest["manifest_sha256"]) == 64


def test_export_fiscal_sources_rejects_owner_duplicated_across_sources(tmp_path, monkeypatch) -> None:
    owner_id = "tenant:" + ("9" * 64)
    shared_database = tmp_path / "fiscal-reserve.sqlite3"
    _create_fiscal_database(shared_database, owner_id)

    tenant_root = tmp_path / "tenant-fiscal"
    digest = "8" * 64
    shard = tenant_root / digest[:2]
    shard.mkdir(parents=True)
    tenant_database = shard / f"{digest}.sqlite3"
    _create_fiscal_database(tenant_database, owner_id)

    with pytest.raises(FiscalSnapshotError, match="mesmo proprietário"):
        export_fiscal_sources(shared_database, tenant_root)
