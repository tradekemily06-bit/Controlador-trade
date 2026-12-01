from __future__ import annotations

"""Explicit tenant-state SQLite -> PostgreSQL migration.

This operator-invoked utility migrates one trusted tenant+subject slice from
SQLiteTenantStorage into PostgresTenantStorage. It is never called at startup.
"""

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


FORMAT = "controlador-tenant-state-migration-v1"


def _json_value(raw: Any) -> Any:
    return json.loads(raw) if isinstance(raw, str) else raw


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def _timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("tenant state updated_at is invalid")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _rows(snapshot: Path, context: TenantContext) -> list[dict[str, Any]]:
    with sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True, timeout=15) as db:
        db.row_factory = sqlite3.Row
        check = db.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise sqlite3.DatabaseError("tenant state snapshot integrity check failed")
        columns = {
            row[1] for row in db.execute('PRAGMA table_info("tenant_state")').fetchall()
        }
        if columns != {"tenant_id", "subject_id", "key", "value_json", "updated_at"}:
            raise sqlite3.DatabaseError("tenant state snapshot schema mismatch")
        raw_rows = db.execute(
            "SELECT key, value_json, updated_at FROM tenant_state "
            "WHERE tenant_id=? AND subject_id=? ORDER BY key",
            (context.tenant_id, context.subject_id),
        ).fetchall()
    result = []
    for row in raw_rows:
        value = _json_value(row["value_json"])
        result.append({
            "key": row["key"],
            "value": value,
            "updated_at": _timestamp(row["updated_at"]),
        })
    return result


def _rows_hash(rows: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update(_canonical(row))
        digest.update(b"\n")
    return digest.hexdigest()


class TenantStateSQLitePostgresMigrator:
    """Migrate one owner slice without reassigning or deleting SQLite history."""

    def __init__(
        self,
        sqlite_storage: SQLiteTenantStorage,
        postgres_storage: PostgresTenantStorage,
    ) -> None:
        if not isinstance(sqlite_storage, SQLiteTenantStorage):
            raise TypeError("SQLiteTenantStorage is required")
        if not isinstance(postgres_storage, PostgresTenantStorage):
            raise TypeError("PostgresTenantStorage is required")
        factory = postgres_storage.connection_factory
        if getattr(factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.sqlite_storage = sqlite_storage
        self.postgres_storage = postgres_storage

    @staticmethod
    def _context(context: TenantContext) -> TenantContext:
        if not isinstance(context, TenantContext):
            raise TypeError("trusted TenantContext is required")
        return context

    def export_snapshot(
        self, context: TenantContext, destination: str | Path
    ) -> dict[str, Any]:
        owner = self._context(context)
        source_entry = self.sqlite_storage.path.expanduser()
        if source_entry.is_symlink() or not source_entry.is_file():
            raise ValueError("tenant state source must be a regular SQLite file")
        source = source_entry.resolve()
        target_entry = Path(destination).expanduser()
        if target_entry.is_symlink() or target_entry.exists():
            raise FileExistsError("tenant state export destination already exists")
        target = target_entry.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        if target == source or target.is_relative_to(source.parent):
            raise ValueError("tenant state export must be outside the live SQLite directory")
        manifest_path = target.with_suffix(target.suffix + ".manifest.json")
        if manifest_path.exists() or manifest_path.is_symlink():
            raise FileExistsError("tenant state export manifest already exists")
        temporary = target.with_name("." + target.name + ".partial")
        if temporary.exists() or temporary.is_symlink():
            raise FileExistsError("temporary tenant state export path already exists")
        try:
            with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=15) as src:
                with sqlite3.connect(temporary, timeout=15) as dst:
                    src.backup(dst)
            rows = _rows(temporary, owner)
            snapshot_hash = hashlib.sha256(temporary.read_bytes()).hexdigest()
            os.replace(temporary, target)
            manifest = {
                "format": FORMAT,
                "tenant_id": owner.tenant_id,
                "subject_id": owner.subject_id,
                "snapshot_sha256": snapshot_hash,
                "snapshot_size_bytes": target.stat().st_size,
                "row_count": len(rows),
                "rows_sha256": _rows_hash(rows),
                "keys": [row["key"] for row in rows],
                "source_deleted": False,
                "execution_authorized": False,
            }
            with manifest_path.open("x", encoding="utf-8") as handle:
                json.dump(manifest, handle, ensure_ascii=False, sort_keys=True, indent=2)
                handle.write("\n")
            return {
                "status": "EXPORTED",
                "snapshot": str(target),
                "manifest": str(manifest_path),
                "details": manifest,
            }
        finally:
            temporary.unlink(missing_ok=True)

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path,
        manifest_path: str | Path,
    ) -> dict[str, Any]:
        owner = self._context(context)
        snapshot_entry = Path(snapshot_path).expanduser()
        manifest_entry = Path(manifest_path).expanduser()
        if snapshot_entry.is_symlink() or not snapshot_entry.is_file():
            raise ValueError("tenant state snapshot must be a regular file")
        if manifest_entry.is_symlink() or not manifest_entry.is_file():
            raise ValueError("tenant state manifest must be a regular file")
        snapshot, manifest_file = snapshot_entry.resolve(), manifest_entry.resolve()
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        snapshot_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        if (
            manifest.get("format") != FORMAT
            or manifest.get("tenant_id") != owner.tenant_id
            or manifest.get("subject_id") != owner.subject_id
            or manifest.get("snapshot_sha256") != snapshot_hash
            or manifest.get("snapshot_size_bytes") != snapshot.stat().st_size
        ):
            raise ValueError("tenant state snapshot manifest, owner, size or hash mismatch")
        rows = _rows(snapshot, owner)
        if (
            manifest.get("row_count") != len(rows)
            or manifest.get("rows_sha256") != _rows_hash(rows)
            or manifest.get("keys") != [row["key"] for row in rows]
        ):
            raise ValueError("tenant state snapshot content does not match its manifest")

        self.postgres_storage.initialize_schema()
        connection = self.postgres_storage.connection_factory()
        if getattr(connection, "autocommit", False):
            connection.autocommit = False
        inserted = unchanged = 0
        reconciled = False
        try:
            with connection.cursor() as cursor:
                for row in rows:
                    cursor.execute(
                        "SELECT value_json, updated_at FROM controlador_tenant_state "
                        "WHERE tenant_id=%s AND subject_id=%s AND key=%s",
                        (owner.tenant_id, owner.subject_id, row["key"]),
                    )
                    existing = cursor.fetchone()
                    if existing is not None:
                        if (
                            _json_value(existing[0]) != row["value"]
                            or _timestamp(existing[1]) != row["updated_at"]
                        ):
                            raise RuntimeError(
                                f"conflicting tenant state key {row['key']!r}; import aborted"
                            )
                        unchanged += 1
                        continue
                    cursor.execute(
                        "INSERT INTO controlador_tenant_state "
                        "(tenant_id, subject_id, key, value_json, updated_at) "
                        "VALUES (%s, %s, %s, %s::jsonb, %s::timestamptz)",
                        (
                            owner.tenant_id, owner.subject_id, row["key"],
                            json.dumps(row["value"], ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                            row["updated_at"],
                        ),
                    )
                    inserted += 1
                cursor.execute(
                    "SELECT key, value_json, updated_at FROM controlador_tenant_state "
                    "WHERE tenant_id=%s AND subject_id=%s ORDER BY key",
                    (owner.tenant_id, owner.subject_id),
                )
                target_rows = [
                    {
                        "key": key,
                        "value": _json_value(value),
                        "updated_at": _timestamp(updated_at),
                    }
                    for key, value, updated_at in cursor.fetchall()
                ]
                if target_rows != rows:
                    raise RuntimeError("tenant state owner-scope reconciliation failed")
                reconciled = True
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return {
            "status": "IMPORTED",
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "inserted": inserted,
            "unchanged": unchanged,
            "idempotent": inserted + unchanged == len(rows),
            "reconciliation_passed": reconciled,
            "source_snapshot_preserved": True,
            "transaction_committed": True,
            "execution_authorized": False,
        }
