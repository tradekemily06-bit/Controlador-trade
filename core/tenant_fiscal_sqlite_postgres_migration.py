"""Controlled, tenant-scoped SQLite -> PostgreSQL fiscal migration.

Exports a consistent SQLite snapshot and authenticated-by-hash manifest, then
imports it transactionally into the shared PostgreSQL fiscal schema. This
module never enables runtime flags, deletes source data, or touches production
unless a caller explicitly supplies that database connection.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from finance.tenant_fiscal_store import TenantFiscalStoreFactory
from security.tenant_context import TenantContext


FISCAL_TABLES = (
    "fiscal_reserve_settings",
    "fiscal_reserve_entries",
    "fiscal_reserve_pending_foreign",
    "fiscal_pending_reviews",
    "fiscal_reserve_pending_domestic",
    "fiscal_domestic_pending_reviews",
)
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _quote(identifier: str) -> str:
    if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
        raise ValueError("unsafe SQL identifier in fiscal migration")
    return '"' + identifier + '"'


def _normalized(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return {"number": str(Decimal(str(value)).normalize())}
    if isinstance(value, (datetime, date)):
        return {"datetime": value.isoformat()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"bytes": bytes(value).hex()}
    return value


def _canonical_row(values: tuple[Any, ...]) -> bytes:
    return json.dumps(
        [_normalized(value) for value in values],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class TenantFiscalSQLitePostgresMigrator:
    """Export/import one trusted tenant+subject fiscal shard.

    The PostgreSQL adapter must expose an attested connection_factory. The
    target tables are the shared schema's controlador_fiscal_* tables.
    """

    def __init__(self, store_factory: TenantFiscalStoreFactory, postgres_storage: Any):
        if not isinstance(store_factory, TenantFiscalStoreFactory):
            raise TypeError("TenantFiscalStoreFactory is required")
        if getattr(postgres_storage, "connection_factory", None) is None:
            raise TypeError("PostgreSQL storage must expose connection_factory")
        connection_factory = postgres_storage.connection_factory
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.store_factory = store_factory
        self.postgres_storage = postgres_storage

    def _source(self, context: TenantContext) -> tuple[Path, str]:
        if not isinstance(context, TenantContext):
            raise TypeError("trusted TenantContext is required")
        if self.store_factory.storage is not None:
            raise RuntimeError("SQLite source is required; refusing PostgreSQL-to-PostgreSQL migration")
        repositories = self.store_factory.get(context)
        if not repositories.database_path:
            raise RuntimeError("tenant fiscal SQLite source path is unavailable")
        source_entry = Path(repositories.database_path).expanduser()
        root = self.store_factory.tenant_root.resolve()
        if source_entry.is_symlink() or not source_entry.is_file():
            raise ValueError("tenant fiscal source is not a regular managed shard")
        source = source_entry.resolve()
        if not source.is_relative_to(root):
            raise ValueError("tenant fiscal source is not a regular managed shard")
        return source, repositories.owner_id

    @staticmethod
    def _inspect_snapshot(snapshot: Path, owner_id: str) -> dict[str, Any]:
        uri = snapshot.resolve().as_uri() + "?mode=ro"
        result: dict[str, Any] = {}
        with sqlite3.connect(uri, uri=True, timeout=15) as db:
            db.execute("PRAGMA foreign_keys=ON")
            integrity = db.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise sqlite3.DatabaseError("SQLite snapshot integrity check failed")
            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            missing = sorted(set(FISCAL_TABLES) - tables)
            if missing:
                raise sqlite3.DatabaseError("fiscal snapshot is missing required tables")
            for table in FISCAL_TABLES:
                columns = [row[1] for row in db.execute(
                    f"PRAGMA table_info({_quote(table)})"
                ).fetchall()]
                if "owner_id" not in columns:
                    raise sqlite3.DatabaseError(f"{table} has no owner_id column")
                primary_key = [
                    row[1] for row in sorted(
                        (row for row in db.execute(
                            f"PRAGMA table_info({_quote(table)})"
                        ).fetchall() if row[5]),
                        key=lambda row: row[5],
                    )
                ]
                if not primary_key:
                    raise sqlite3.DatabaseError(f"{table} has no primary key")
                # Use the same explicit column order for export hashing and
                # import/reconciliation. PRAGMA order can differ from SELECT *
                # order after legacy ALTER TABLE migrations.
                names = columns
                rows = db.execute(
                    f"SELECT " + ", ".join(_quote(column) for column in names) +
                    f" FROM {_quote(table)} ORDER BY " +
                    ", ".join(_quote(column) for column in primary_key)
                ).fetchall()
                owner_index = names.index("owner_id")
                if any(row[owner_index] != owner_id for row in rows):
                    raise PermissionError(f"{table} contains rows outside the authenticated owner")
                table_hash = hashlib.sha256()
                for row in rows:
                    table_hash.update(_canonical_row(tuple(row)))
                    table_hash.update(b"\n")
                result[table] = {
                    "columns": names,
                    "primary_key": primary_key,
                    "row_count": len(rows),
                    "sha256": table_hash.hexdigest(),
                }
            violations = db.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise sqlite3.DatabaseError("fiscal snapshot foreign-key check failed")
        return result

    def export_snapshot(
        self, context: TenantContext, destination: str | Path
    ) -> dict[str, Any]:
        source, owner_id = self._source(context)
        target_entry = Path(destination).expanduser()
        if target_entry.is_symlink() or target_entry.exists():
            raise FileExistsError("fiscal export destination already exists")
        target = target_entry.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        if target == source or target.is_relative_to(self.store_factory.runtime_dir):
            raise ValueError("fiscal export must be outside the live runtime directory")
        temporary = target.with_name("." + target.name + ".partial")
        if temporary.exists() or temporary.is_symlink():
            raise FileExistsError("temporary fiscal export path already exists")
        try:
            source_uri = source.as_uri() + "?mode=ro"
            with sqlite3.connect(source_uri, uri=True, timeout=15) as src:
                with sqlite3.connect(temporary, timeout=15) as dst:
                    src.backup(dst)
            tables = self._inspect_snapshot(temporary, owner_id)
            snapshot_hash = _sha256_file(temporary)
            os.replace(temporary, target)
            manifest = {
                "format": "controlador-tenant-fiscal-migration-v1",
                "owner_id": owner_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "snapshot_sha256": snapshot_hash,
                "snapshot_size_bytes": target.stat().st_size,
                "tables": tables,
                "source_deleted": False,
                "execution_authorized": False,
            }
            manifest_path = target.with_suffix(target.suffix + ".manifest.json")
            if manifest_path.exists() or manifest_path.is_symlink():
                target.unlink(missing_ok=True)
                raise FileExistsError("fiscal export manifest already exists")
            with manifest_path.open("x", encoding="utf-8") as handle:
                json.dump(manifest, handle, ensure_ascii=False, sort_keys=True, indent=2)
                handle.write("\n")
            return {"status": "EXPORTED", "snapshot": str(target),
                    "manifest": str(manifest_path), "details": manifest}
        finally:
            temporary.unlink(missing_ok=True)

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path,
        manifest_path: str | Path,
    ) -> dict[str, Any]:
        if not isinstance(context, TenantContext):
            raise TypeError("trusted TenantContext is required")
        _source, owner_id = self._source(context)
        snapshot_entry = Path(snapshot_path).expanduser()
        manifest_entry = Path(manifest_path).expanduser()
        if snapshot_entry.is_symlink() or not snapshot_entry.is_file():
            raise ValueError("fiscal snapshot must be a regular file")
        if manifest_entry.is_symlink() or not manifest_entry.is_file():
            raise ValueError("fiscal manifest must be a regular file")
        snapshot = snapshot_entry.resolve()
        manifest_file = manifest_entry.resolve()
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if (
            manifest.get("format") != "controlador-tenant-fiscal-migration-v1"
            or manifest.get("owner_id") != owner_id
            or manifest.get("snapshot_sha256") != _sha256_file(snapshot)
            or manifest.get("snapshot_size_bytes") != snapshot.stat().st_size
        ):
            raise ValueError("fiscal snapshot manifest, owner, size or hash mismatch")
        actual_tables = self._inspect_snapshot(snapshot, owner_id)
        if actual_tables != manifest.get("tables"):
            raise ValueError("fiscal snapshot content does not match its manifest")

        self.postgres_storage.initialize_schema()
        connection = self.postgres_storage.connection_factory()
        # The entire import must be one transaction, even if the provider's
        # connection factory normally opts into autocommit.
        if getattr(connection, "autocommit", False):
            connection.autocommit = False
        inserted = {table: 0 for table in FISCAL_TABLES}
        unchanged = {table: 0 for table in FISCAL_TABLES}
        reconciled = {}
        try:
            with sqlite3.connect(
                snapshot.as_uri() + "?mode=ro", uri=True, timeout=15
            ) as source_db:
                source_db.row_factory = sqlite3.Row
                for table in FISCAL_TABLES:
                    spec = manifest["tables"][table]
                    columns = spec["columns"]
                    pk = spec["primary_key"]
                    quoted_columns = ", ".join(_quote(name) for name in columns)
                    target_table = _quote("controlador_" + table)
                    with connection.cursor() as cursor:
                        cursor.execute(f"SELECT * FROM {target_table} LIMIT 0")
                        target_columns = [
                            getattr(item, "name", item[0])
                            for item in (cursor.description or ())
                        ]
                        if not set(columns).issubset(target_columns):
                            raise RuntimeError(f"PostgreSQL schema mismatch for {table}")
                    rows = source_db.execute(
                        f"SELECT {quoted_columns} FROM {_quote(table)} ORDER BY " +
                        ", ".join(_quote(column) for column in pk)
                    ).fetchall()
                    for row in rows:
                        values = tuple(row[column] for column in columns)
                        where = " AND ".join(_quote(column) + "=%s" for column in pk)
                        key_values = tuple(row[column] for column in pk)
                        with connection.cursor() as cursor:
                            cursor.execute(
                                f"SELECT {quoted_columns} FROM {target_table} WHERE {where}",
                                key_values,
                            )
                            existing = cursor.fetchone()
                            if existing is not None:
                                if _canonical_row(tuple(existing)) != _canonical_row(values):
                                    raise RuntimeError(
                                        f"conflicting existing fiscal row in {table}; import aborted"
                                    )
                                unchanged[table] += 1
                                continue
                            placeholders = ", ".join(["%s"] * len(columns))
                            cursor.execute(
                                f"INSERT INTO {target_table} ({quoted_columns}) "
                                f"VALUES ({placeholders})",
                                values,
                            )
                            inserted[table] += 1
                # Reconcile the complete owner slice, not only the rows this
                # invocation attempted to insert. Unexpected target-only rows
                # therefore abort and roll back the entire import.
                for table in FISCAL_TABLES:
                    spec = manifest["tables"][table]
                    columns = spec["columns"]
                    pk = spec["primary_key"]
                    target_table = _quote("controlador_" + table)
                    quoted_columns = ", ".join(_quote(name) for name in columns)
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"SELECT {quoted_columns} FROM {target_table} "
                            f"WHERE {_quote('owner_id')}=%s ORDER BY " +
                            ", ".join(_quote(column) for column in pk),
                            (owner_id,),
                        )
                        target_rows = cursor.fetchall()
                    digest = hashlib.sha256()
                    for target_row in target_rows:
                        digest.update(_canonical_row(tuple(target_row)))
                        digest.update(b"\\n")
                    actual = {
                        "row_count": len(target_rows),
                        "sha256": digest.hexdigest(),
                    }
                    expected = {
                        "row_count": spec["row_count"],
                        "sha256": spec["sha256"],
                    }
                    if actual != expected:
                        source_rows = source_db.execute(
                            f"SELECT {quoted_columns} FROM {_quote(table)} "
                            f"WHERE {_quote('owner_id')}=? ORDER BY " +
                            ", ".join(_quote(column) for column in pk),
                            (owner_id,),
                        ).fetchall()
                        mismatch_columns = []
                        if len(source_rows) == len(target_rows):
                            for index, column in enumerate(columns):
                                if any(
                                    _normalized(source_row[index]) != _normalized(target_row[index])
                                    for source_row, target_row in zip(source_rows, target_rows)
                                ):
                                    mismatch_columns.append(column)
                        raise RuntimeError(
                            f"fiscal owner-scope reconciliation failed for {table}: "
                            f"actual_count={actual['row_count']} expected_count={expected['row_count']} "
                            f"mismatch_columns={mismatch_columns}"
                        )
                    reconciled[table] = actual
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {
            "status": "IMPORTED",
            "owner_id": owner_id,
            "inserted": inserted,
            "unchanged": unchanged,
            "idempotent": all(
                inserted[table] + unchanged[table] == manifest["tables"][table]["row_count"]
                for table in FISCAL_TABLES
            ),
            "reconciled": reconciled,
            "reconciliation_passed": len(reconciled) == len(FISCAL_TABLES),
            "source_snapshot_preserved": True,
            "transaction_committed": True,
            "execution_authorized": False,
        }
