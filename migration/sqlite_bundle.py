from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile
from io import BytesIO
from typing import Callable


class MigrationBundleError(RuntimeError):
    pass


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _encode_value(value: object) -> object:
    if isinstance(value, bytes):
        return {"$sqlite_type": "blob", "base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float) and not math.isfinite(value):
        raise MigrationBundleError("non-finite SQLite REAL values require manual normalization")
    if value is None or isinstance(value, (str, int, float)):
        return value
    raise MigrationBundleError(f"unsupported SQLite value type: {type(value).__name__}")


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _open_readonly_snapshot(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    uri = f"file:{quote(str(path.resolve()))}?mode=ro"
    source = sqlite3.connect(uri, uri=True)
    snapshot = sqlite3.connect(":memory:")
    try:
        source.backup(snapshot)
    finally:
        source.close()
    return snapshot


def build_sqlite_bundle(
    *,
    sources: dict[str, str | Path],
    tenant_id: str,
    quiescence_check: Callable[[], bool],
) -> bytes:
    """Build a verified read-only export; never modifies or deletes source databases.

    The caller must stop writers across all source databases before invoking this
    function. SQLite snapshots are consistent per file, not a cross-database
    transaction, so the explicit quiescence gate is mandatory.
    """
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required")
    if not isinstance(sources, dict) or not sources:
        raise ValueError("at least one named SQLite source is required")
    if not callable(quiescence_check) or not quiescence_check():
        raise MigrationBundleError("runtime must be quiescent before a multi-database snapshot")

    names = list(sources)
    if len(set(names)) != len(names):
        raise ValueError("source names must be unique")
    for name in names:
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("source names must be non-empty and at most 80 characters")

    output = BytesIO()
    manifest = {
        "format": "controlador-sqlite-migration-bundle",
        "format_version": 1,
        "tenant_id": tenant_id.strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_count": len(sources),
        "databases": [],
    }

    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for db_index, (logical_name, source_path) in enumerate(sources.items()):
            snapshot = _open_readonly_snapshot(Path(source_path))
            try:
                integrity = snapshot.execute("PRAGMA quick_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    raise MigrationBundleError(f"SQLite integrity check failed for {logical_name}")

                schema_rows = snapshot.execute(
                    """
                    SELECT type, name, tbl_name, sql
                    FROM sqlite_master
                    WHERE name NOT LIKE 'sqlite_%'
                    ORDER BY type, name
                    """
                ).fetchall()
                schema = [
                    {"type": row[0], "name": row[1], "table": row[2], "sql": row[3]}
                    for row in schema_rows
                ]
                schema_bytes = _canonical(schema)
                schema_path = f"db{db_index:03d}/schema.json"
                archive.writestr(schema_path, schema_bytes)

                table_manifest = []
                table_names = [
                    row[0] for row in snapshot.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                ]
                for table_index, table_name in enumerate(table_names):
                    quoted = _quote_identifier(table_name)
                    columns = snapshot.execute(f"PRAGMA table_info({quoted})").fetchall()
                    column_names = [column[1] for column in columns]
                    primary_key = [column[1] for column in sorted(columns, key=lambda item: item[5]) if column[5]]
                    order = primary_key or column_names
                    order_sql = ", ".join(_quote_identifier(column) for column in order)
                    cursor = snapshot.execute(f"SELECT * FROM {quoted} ORDER BY {order_sql}")
                    rows_path = f"db{db_index:03d}/table{table_index:04d}.jsonl"
                    digest = hashlib.sha256()
                    row_count = 0
                    row_buffer = BytesIO()
                    for row in cursor:
                        record = {
                            "columns": column_names,
                            "values": [_encode_value(value) for value in row],
                        }
                        line = _canonical(record) + b"\n"
                        row_buffer.write(line)
                        digest.update(line)
                        row_count += 1
                    archive.writestr(rows_path, row_buffer.getvalue())
                    table_manifest.append({
                        "name": table_name,
                        "columns": column_names,
                        "primary_key": primary_key,
                        "row_count": row_count,
                        "rows_path": rows_path,
                        "rows_sha256": digest.hexdigest(),
                    })

                manifest["databases"].append({
                    "logical_name": logical_name,
                    "source_filename": Path(source_path).name,
                    "user_version": snapshot.execute("PRAGMA user_version").fetchone()[0],
                    "schema_path": schema_path,
                    "schema_sha256": hashlib.sha256(schema_bytes).hexdigest(),
                    "tables": table_manifest,
                })
            finally:
                snapshot.close()

        archive.writestr("manifest.json", _canonical(manifest))

    bundle = output.getvalue()
    verify_sqlite_bundle(bundle, expected_tenant_id=tenant_id.strip())
    return bundle


def verify_sqlite_bundle(bundle: bytes, *, expected_tenant_id: str | None = None) -> dict[str, object]:
    if not isinstance(bundle, bytes) or not bundle:
        raise ValueError("bundle must be non-empty bytes")
    try:
        with ZipFile(BytesIO(bundle), "r") as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or any(
                name.startswith("/") or "\\\\" in name
                or any(part in ("", ".", "..") for part in name.split("/"))
                for name in names
            ):
                raise MigrationBundleError("bundle contains duplicate or unsafe archive paths")
            manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("format") != "controlador-sqlite-migration-bundle" or manifest.get("format_version") != 1:
                raise MigrationBundleError("unsupported migration bundle format")
            if expected_tenant_id is not None and manifest.get("tenant_id") != expected_tenant_id:
                raise MigrationBundleError("migration bundle tenant does not match requested tenant")
            database_count = 0
            table_count = 0
            total_rows = 0
            for database in manifest.get("databases", []):
                database_count += 1
                schema = archive.read(database["schema_path"])
                if hashlib.sha256(schema).hexdigest() != database["schema_sha256"]:
                    raise MigrationBundleError("SQLite schema digest mismatch")
                for table in database["tables"]:
                    raw = archive.read(table["rows_path"])
                    if hashlib.sha256(raw).hexdigest() != table["rows_sha256"]:
                        raise MigrationBundleError("SQLite table digest mismatch")
                    lines = raw.splitlines()
                    if len(lines) != table["row_count"]:
                        raise MigrationBundleError("SQLite table row count mismatch")
                    for line in lines:
                        json.loads(line)
                    table_count += 1
                    total_rows += len(lines)
            if database_count != manifest.get("source_count"):
                raise MigrationBundleError("SQLite source count mismatch")
            return {
                "verified": True,
                "tenant_id": manifest["tenant_id"],
                "database_count": database_count,
                "table_count": table_count,
                "row_count": total_rows,
                "bundle_sha256": hashlib.sha256(bundle).hexdigest(),
            }
    except MigrationBundleError:
        raise
    except Exception as exc:
        raise MigrationBundleError("SQLite migration bundle is invalid or incomplete") from exc
