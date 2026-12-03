import json
import sqlite3

import pytest

from finance.fiscal_inventory_cli import build_offline_inventory


def test_offline_inventory_hashes_database_and_sidecars_without_mutation(tmp_path):
    database = tmp_path / "protected-copy.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE fiscal_reserve_entries "
            "(entry_id TEXT PRIMARY KEY, owner_id TEXT, realized_result_brl REAL)"
        )
        db.execute(
            "INSERT INTO fiscal_reserve_entries VALUES ('private-id', 'private-owner', 9876.54)"
        )

    before_bytes = database.read_bytes()
    report = build_offline_inventory(str(database), closed_copy_confirmed=True)

    assert report["status"] == "INVENTORY_ONLY_NO_MIGRATION"
    assert report["input_policy"]["database_and_sidecars_unchanged"] is True
    assert report["file_manifest"][database.name]["sha256"]
    assert report["inventory"]["tables"]["fiscal_reserve_entries"]["row_count"] == 1
    assert report["migration_gate"]["ready"] is False
    assert report["migration_gate"]["automatic_owner_assignment"] is False
    assert database.read_bytes() == before_bytes
    rendered = json.dumps(report)
    assert "private-owner" not in rendered
    assert "private-id" not in rendered
    assert "9876.54" not in rendered


def test_offline_inventory_requires_explicit_closed_copy_confirmation(tmp_path):
    database = tmp_path / "copy.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE fiscal_reserve_entries (entry_id TEXT PRIMARY KEY)")

    with pytest.raises(ValueError, match="closed, protected copy"):
        build_offline_inventory(str(database), closed_copy_confirmed=False)


def test_offline_inventory_rejects_symlink_input(tmp_path):
    database = tmp_path / "real.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE fiscal_reserve_entries (entry_id TEXT PRIMARY KEY)")
    link = tmp_path / "linked.sqlite3"
    try:
        link.symlink_to(database)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")

    with pytest.raises(ValueError, match="symbolic links"):
        build_offline_inventory(str(link), closed_copy_confirmed=True)
