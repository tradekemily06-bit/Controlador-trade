from __future__ import annotations

"""Global append-only SQLite -> PostgreSQL migration for economic calendar history."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

_FORMAT = "controlador-economic-calendar-migration-v1"
_TABLE = "economic_calendar_observations"
_TARGET = "controlador_economic_calendar_observations"
_COLUMNS = (
    "source_id","source_event_id","observed_at","scheduled_at",
    "scheduled_date","status","impact","payload_json",
)
_KEY = ("source_id","source_event_id","observed_at")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EconomicCalendarSQLitePostgresMigrator:
    """Migrate global source observations without tenant reassignment or mutation."""

    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("economic calendar SQLite source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    def export_snapshot(self, destination: str | Path) -> dict[str, Any]:
        path = Path(destination)
        if path.exists() or path.is_symlink():
            raise FileExistsError("economic calendar snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
        source.row_factory = sqlite3.Row
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("economic calendar SQLite integrity check failed")
            tables = {str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if _TABLE not in tables:
                raise ValueError("economic calendar source table is missing")
            source.execute("BEGIN")
            rows = source.execute(
                f"SELECT {','.join(_COLUMNS)} FROM {_TABLE} "
                "ORDER BY source_id,source_event_id,observed_at"
            ).fetchall()
            observations = [{column: row[column] for column in _COLUMNS} for row in rows]
            source.rollback()
        finally:
            source.close()
        payload = {"format": _FORMAT, "observations": observations}
        encoded = _canonical(payload).encode("utf-8")
        with path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT, "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded), "observation_count": len(observations),
            "source_preserved": True, "append_only": True,
        }

    def import_snapshot(
        self, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("economic calendar snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("economic calendar snapshot checksum or size mismatch")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("economic calendar snapshot must be an object")
        rows = payload.get("observations")
        if payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported economic calendar snapshot format")
        if not isinstance(rows, list) or len(rows) != manifest.get("observation_count"):
            raise ValueError("economic calendar snapshot count mismatch")
        expected: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        for item in rows:
            if not isinstance(item, dict) or set(item) != set(_COLUMNS):
                raise ValueError("invalid economic calendar observation shape")
            key = tuple(item[column] for column in _KEY)
            if key in expected:
                raise ValueError("duplicate economic calendar source observation")
            expected[key] = tuple(item[column] for column in _COLUMNS)

        connection = self.connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT {','.join(_COLUMNS)} FROM {_TARGET} "
                "ORDER BY source_id,source_event_id,observed_at FOR UPDATE"
            )
            existing_rows = cursor.fetchall()
            existing = {
                tuple(row[_COLUMNS.index(column)] for column in _KEY): tuple(row)
                for row in existing_rows
            }
            inserted = unchanged = 0
            for item in rows:
                key = tuple(item[column] for column in _KEY)
                values = tuple(item[column] for column in _COLUMNS)
                current = existing.get(key)
                if current is not None:
                    if current != values:
                        raise ValueError("economic calendar observation conflict")
                    unchanged += 1
                    continue
                cursor.execute(
                    f"INSERT INTO {_TARGET} ({','.join(_COLUMNS)}) "
                    f"VALUES ({','.join(['%s'] * len(_COLUMNS))})",
                    values,
                )
                inserted += 1
            if set(existing) - set(expected):
                raise ValueError("target contains economic calendar observations absent from snapshot")
            connection.commit()
            return {
                "status": "IMPORTED", "inserted": inserted, "unchanged": unchanged,
                "reconciliation_passed": True, "transaction_committed": True,
                "source_preserved": True, "append_only": True,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
