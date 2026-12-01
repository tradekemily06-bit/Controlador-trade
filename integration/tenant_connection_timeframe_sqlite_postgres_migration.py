from __future__ import annotations

"""Owner-scoped migration for per-connection timeframe watches, results and outbox."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_FORMAT = "controlador-tenant-connection-timeframe-migration-v1"
_TABLES = (
    ("tenant_connection_timeframe_watch", "controlador_tenant_connection_timeframe_watch",
     ("connection_id","symbol","timeframe"),
     ("tenant_id","subject_id","connection_id","symbol","timeframe","enabled","created_at",
      "last_processed_candle","last_signal","last_status","last_error")),
    ("tenant_connection_timeframe_results", "controlador_tenant_connection_timeframe_results",
     ("connection_id","symbol","timeframe","candle_at"),
     ("tenant_id","subject_id","connection_id","symbol","timeframe","candle_at","result_json","recorded_at")),
    ("tenant_connection_notification_outbox", "controlador_tenant_connection_notification_outbox",
     ("event_id",),
     ("event_id","tenant_id","subject_id","connection_id","symbol","timeframe","candle_at",
      "result_json","created_at","attempts","lease_until","lease_token","delivered_at","dead_at","last_error")),
)
_EPHEMERAL_TABLE = "tenant_connection_timeframe_processing_lease"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TenantConnectionTimeframeSQLitePostgresMigrator:
    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("tenant timeframe SQLite source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    def export_snapshot(self, context: TenantContext, destination: str | Path) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(destination)
        if path.exists() or path.is_symlink():
            raise FileExistsError("timeframe snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
        source.row_factory = sqlite3.Row
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("tenant timeframe SQLite integrity check failed")
            source.execute("BEGIN")
            available = {str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            tables: dict[str, list[dict[str, Any]]] = {}
            for source_table, _, keys, columns in _TABLES:
                if source_table not in available:
                    raise ValueError(f"required timeframe table missing: {source_table}")
                rows = source.execute(
                    f"SELECT {','.join(columns)} FROM {source_table} "
                    "WHERE tenant_id=? AND subject_id=? ORDER BY " + ",".join(keys),
                    (trusted.tenant_id, trusted.subject_id),
                ).fetchall()
                items = []
                for row in rows:
                    item = {column: row[column] for column in columns}
                    if source_table == "tenant_connection_notification_outbox":
                        # Old worker leases cannot be trusted after cutover. Requeue
                        # only unfinished events; retain attempts and terminal states.
                        if item["delivered_at"] is None and item["dead_at"] is None:
                            item["lease_until"] = None
                            item["lease_token"] = None
                    items.append(item)
                tables[source_table] = items
            if _EPHEMERAL_TABLE not in available:
                raise ValueError("timeframe processing lease table is missing")
            ephemeral_count = int(source.execute(
                f"SELECT count(*) FROM {_EPHEMERAL_TABLE}"
            ).fetchone()[0])
            source.rollback()
        finally:
            source.close()
        payload = {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "tables": tables,
            "processing_leases_omitted": ephemeral_count,
        }
        encoded = _canonical(payload).encode("utf-8")
        with path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded),
            "row_counts": {name: len(rows) for name, rows in tables.items()},
            "processing_leases_omitted": ephemeral_count,
            "inflight_outbox_leases_released": True, "source_preserved": True,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("timeframe snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("timeframe snapshot checksum or size mismatch")
        payload = json.loads(raw)
        owner = (trusted.tenant_id, trusted.subject_id)
        if not isinstance(payload, dict) or payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported timeframe snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != owner or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != owner:
            raise PermissionError("timeframe snapshot owner mismatch")
        tables = payload.get("tables")
        if not isinstance(tables, dict) or set(tables) != {item[0] for item in _TABLES}:
            raise ValueError("timeframe snapshot table inventory mismatch")
        counts = {name: len(rows) for name, rows in tables.items()}
        if manifest.get("row_counts") != counts:
            raise ValueError("timeframe snapshot row counts mismatch")

        connection = self.connection_factory()
        cursor = None
        results: dict[str, dict[str, int]] = {}
        try:
            cursor = connection.cursor()
            for source_table, target_table, keys, columns in _TABLES:
                cursor.execute(
                    f"SELECT {','.join(columns)} FROM {target_table} "
                    "WHERE tenant_id=%s AND subject_id=%s ORDER BY " + ",".join(keys) + " FOR UPDATE",
                    owner,
                )
                existing_rows = cursor.fetchall()
                existing = {}
                for row in existing_rows:
                    values = tuple(row)
                    existing[tuple(values[columns.index(key)] for key in keys)] = values
                expected = {}
                inserted = unchanged = 0
                for item in tables[source_table]:
                    if not isinstance(item, dict) or set(item) != set(columns):
                        raise ValueError(f"invalid timeframe row shape: {source_table}")
                    if (item["tenant_id"], item["subject_id"]) != owner:
                        raise PermissionError("timeframe row owner mismatch")
                    key = tuple(item[column] for column in keys)
                    if key in expected:
                        raise ValueError(f"duplicate timeframe key: {source_table}")
                    values = tuple(item[column] for column in columns)
                    expected[key] = values
                    current = existing.get(key)
                    if current is not None:
                        if current != values:
                            raise ValueError(f"timeframe conflict in {source_table}")
                        unchanged += 1
                        continue
                    cursor.execute(
                        f"INSERT INTO {target_table} ({','.join(columns)}) "
                        f"VALUES ({','.join(['%s'] * len(columns))})",
                        values,
                    )
                    inserted += 1
                if set(existing) - set(expected):
                    raise ValueError(f"target-only owner rows in {source_table}")
                results[source_table] = {"inserted": inserted, "unchanged": unchanged}
            connection.commit()
            return {
                "status": "IMPORTED", "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id, "tables": results,
                "processing_leases_omitted": payload.get("processing_leases_omitted", 0),
                "reconciliation_passed": True, "transaction_committed": True,
                "source_preserved": True, "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
