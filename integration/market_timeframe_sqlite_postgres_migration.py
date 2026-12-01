from __future__ import annotations

"""Owner-scoped SQLite -> PostgreSQL migration for generic market timeframe watches."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_FORMAT = "controlador-market-timeframe-monitor-v1"
_TABLES = (
    (
        "market_timeframe_watch_v2",
        "controlador_market_timeframe_watch_v2",
        ("symbol", "timeframe"),
        ("tenant_id", "subject_id", "symbol", "timeframe", "enabled", "created_at",
         "last_processed_candle", "last_signal", "last_status", "last_error"),
    ),
    (
        "market_timeframe_results_v2",
        "controlador_market_timeframe_results_v2",
        ("symbol", "timeframe", "candle_at"),
        ("tenant_id", "subject_id", "symbol", "timeframe", "candle_at", "result_json", "recorded_at"),
    ),
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class MarketTimeframeSQLitePostgresMigrator:
    """Snapshot and import one trusted tenant+subject slice; never migrate worker leases."""

    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("market timeframe SQLite source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    def export_snapshot(self, context: TenantContext, destination: str | Path) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        target = Path(destination)
        if target.exists() or target.is_symlink():
            raise FileExistsError("market timeframe snapshot destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(
            f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True
        )
        source.row_factory = sqlite3.Row
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("market timeframe SQLite integrity check failed")
            source.execute("BEGIN")
            available = {
                str(row[0]) for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            tables: dict[str, list[dict[str, Any]]] = {}
            for source_table, _, keys, columns in _TABLES:
                if source_table not in available:
                    raise ValueError(f"required market timeframe table missing: {source_table}")
                rows = source.execute(
                    f"SELECT {','.join(columns)} FROM {source_table} "
                    "WHERE tenant_id=? AND subject_id=? ORDER BY " + ",".join(keys),
                    (trusted.tenant_id, trusted.subject_id),
                ).fetchall()
                tables[source_table] = [
                    {column: row[column] for column in columns} for row in rows
                ]
            legacy_verified: dict[str, int] = {}
            if "market_timeframe_watch" in available:
                legacy_rows = source.execute(
                    "SELECT symbol,timeframe,enabled,created_at,last_processed_candle,last_signal,last_status,last_error "
                    "FROM market_timeframe_watch ORDER BY symbol,timeframe"
                ).fetchall()
                for legacy in legacy_rows:
                    mapped = source.execute(
                        "SELECT enabled,created_at,last_processed_candle,last_signal,last_status,last_error "
                        "FROM market_timeframe_watch_v2 WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=?",
                        (trusted.tenant_id, trusted.subject_id, legacy["symbol"], legacy["timeframe"]),
                    ).fetchone()
                    if mapped is None or tuple(mapped) != tuple(legacy[key] for key in (
                        "enabled","created_at","last_processed_candle","last_signal","last_status","last_error"
                    )):
                        raise ValueError("legacy market timeframe watches must be mapped to the trusted owner before export")
                legacy_verified["market_timeframe_watch"] = len(legacy_rows)
            if "market_timeframe_results" in available:
                legacy_rows = source.execute(
                    "SELECT symbol,timeframe,candle_at,result_json,recorded_at "
                    "FROM market_timeframe_results ORDER BY symbol,timeframe,candle_at"
                ).fetchall()
                for legacy in legacy_rows:
                    mapped = source.execute(
                        "SELECT result_json,recorded_at FROM market_timeframe_results_v2 "
                        "WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=? AND candle_at=?",
                        (trusted.tenant_id, trusted.subject_id, legacy["symbol"], legacy["timeframe"], legacy["candle_at"]),
                    ).fetchone()
                    if mapped is None or tuple(mapped) != (legacy["result_json"], legacy["recorded_at"]):
                        raise ValueError("legacy market timeframe results must be mapped to the trusted owner before export")
                legacy_verified["market_timeframe_results"] = len(legacy_rows)
            lease_count = 0
            if "market_timeframe_processing_lease" in available:
                lease_count = int(source.execute(
                    "SELECT count(*) FROM market_timeframe_processing_lease"
                ).fetchone()[0])
            source.rollback()
        finally:
            source.close()

        payload = {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "tables": tables,
            "processing_leases_omitted": lease_count,
            "legacy_rows_verified": legacy_verified,
        }
        encoded = _canonical(payload).encode("utf-8")
        with target.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded),
            "row_counts": {name: len(rows) for name, rows in tables.items()},
            "processing_leases_omitted": lease_count,
            "legacy_rows_verified": legacy_verified,
            "source_preserved": True,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        snapshot = Path(snapshot_path)
        if not snapshot.is_file() or snapshot.is_symlink():
            raise ValueError("market timeframe snapshot must be a regular file")
        raw = snapshot.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("market timeframe snapshot checksum or size mismatch")
        payload = json.loads(raw)
        owner = (trusted.tenant_id, trusted.subject_id)
        if not isinstance(payload, dict) or payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported market timeframe snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != owner or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != owner:
            raise PermissionError("market timeframe snapshot owner mismatch")
        tables = payload.get("tables")
        expected_tables = {item[0] for item in _TABLES}
        if not isinstance(tables, dict) or set(tables) != expected_tables:
            raise ValueError("market timeframe snapshot table inventory mismatch")
        counts = {
            name: len(rows) if isinstance(rows, list) else -1
            for name, rows in tables.items()
        }
        if manifest.get("row_counts") != counts or any(value < 0 for value in counts.values()):
            raise ValueError("market timeframe snapshot row counts mismatch")
        if manifest.get("legacy_rows_verified") != payload.get("legacy_rows_verified", {}):
            raise ValueError("market timeframe legacy mapping manifest mismatch")
        if manifest.get("processing_leases_omitted") != payload.get("processing_leases_omitted", 0):
            raise ValueError("market timeframe processing lease manifest mismatch")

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
                        raise ValueError(f"invalid market timeframe row shape: {source_table}")
                    if (item["tenant_id"], item["subject_id"]) != owner:
                        raise PermissionError("market timeframe row owner mismatch")
                    key = tuple(item[column] for column in keys)
                    if key in expected:
                        raise ValueError(f"duplicate market timeframe key: {source_table}")
                    values = tuple(item[column] for column in columns)
                    expected[key] = values
                    current = existing.get(key)
                    if current is not None:
                        if current != values:
                            raise ValueError(f"market timeframe conflict in {source_table}")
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
                "status": "IMPORTED",
                "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id,
                "tables": results,
                "processing_leases_omitted": payload.get("processing_leases_omitted", 0),
                "legacy_rows_verified": payload.get("legacy_rows_verified", {}),
                "reconciliation_passed": True,
                "transaction_committed": True,
                "source_preserved": True,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
