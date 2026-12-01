from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from zipfile import ZipFile
from io import BytesIO

import pytest

from migration.sqlite_bundle import MigrationBundleError, build_sqlite_bundle, verify_sqlite_bundle


def make_db(path: Path):
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE decisions (id TEXT PRIMARY KEY, score REAL, note TEXT, raw BLOB)")
    connection.execute("INSERT INTO decisions VALUES (?, ?, ?, ?)", ("d-1", 82.5, "ok", b"\x00\x01"))
    connection.execute("INSERT INTO decisions VALUES (?, ?, ?, ?)", ("d-2", 70.0, None, b""))
    connection.execute("CREATE INDEX idx_decisions_score ON decisions(score)")
    connection.execute("PRAGMA user_version=7")
    connection.commit()
    connection.close()


def test_bundle_verifies_schema_rows_blobs_and_preserves_source(tmp_path):
    source = tmp_path / "decision-memory.sqlite"
    make_db(source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()

    bundle = build_sqlite_bundle(
        sources={"decision-memory": source},
        tenant_id="tenant-a",
        quiescence_check=lambda: True,
    )

    result = verify_sqlite_bundle(bundle, expected_tenant_id="tenant-a")
    after = hashlib.sha256(source.read_bytes()).hexdigest()
    assert result["verified"] is True
    assert result["database_count"] == 1
    assert result["table_count"] == 1
    assert result["row_count"] == 2
    assert before == after


def test_multiple_database_snapshot_requires_quiescence(tmp_path):
    source = tmp_path / "state.sqlite"
    make_db(source)
    with pytest.raises(MigrationBundleError, match="quiescent"):
        build_sqlite_bundle(
            sources={"state": source},
            tenant_id="tenant-a",
            quiescence_check=lambda: False,
        )


def test_bundle_rejects_wrong_tenant_and_tampered_table(tmp_path):
    source = tmp_path / "state.sqlite"
    make_db(source)
    bundle = build_sqlite_bundle(
        sources={"state": source},
        tenant_id="tenant-a",
        quiescence_check=lambda: True,
    )
    with pytest.raises(MigrationBundleError, match="tenant"):
        verify_sqlite_bundle(bundle, expected_tenant_id="tenant-b")

    output = BytesIO()
    with ZipFile(BytesIO(bundle), "r") as original, ZipFile(output, "w") as modified:
        for name in original.namelist():
            data = original.read(name)
            if name.endswith(".jsonl"):
                data += b'{"tampered":true}\n'
            modified.writestr(name, data)
    with pytest.raises(MigrationBundleError, match="digest"):
        verify_sqlite_bundle(output.getvalue())


def test_corrupt_sqlite_source_is_rejected(tmp_path):
    source = tmp_path / "broken.sqlite"
    source.write_bytes(b"not-a-sqlite-database")
    with pytest.raises(sqlite3.DatabaseError):
        build_sqlite_bundle(
            sources={"broken": source},
            tenant_id="tenant-a",
            quiescence_check=lambda: True,
        )
