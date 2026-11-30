from __future__ import annotations

"""Owner-scoped SQLite -> PostgreSQL migration for immutable analyst research ledgers."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


_FORMAT = "controlador-tenant-research-ledgers-v1"

# Source table, PostgreSQL table, stable key columns, copied columns.
_SOURCE_DB = {"tenant_signal_evidence":"signal_evidence","tenant_signal_outcomes":"signal_evidence","tenant_market_snapshots":"market_snapshots","tenant_strategy_experiment_locks":"strategy_trials","tenant_strategy_trials":"strategy_trials","tenant_strategy_robustness_assessments":"strategy_trials","tenant_operation_learning_locks":"operation_learning","tenant_operation_learning":"operation_learning"}

_TABLES = (
    ("tenant_signal_evidence", "controlador_tenant_signal_evidence",
     ("signal_id",),
     ("tenant_id","subject_id","source_id","signal_id","symbol","timeframe","direction",
      "model_version","evidence_score","score_semantics","candle_close_at","observed_at",
      "valid_until","provenance")),
    ("tenant_signal_outcomes", "controlador_tenant_signal_outcomes",
     ("signal_id",),
     ("tenant_id","subject_id","signal_id","outcome","outcome_status","outcome_definition",
      "candle_open_at","candle_close_at","provenance","net_profit_status")),
    ("tenant_market_snapshots", "controlador_tenant_market_snapshots",
     ("snapshot_id",),
     ("tenant_id","subject_id","snapshot_id","source_id","symbol","timeframe","received_at",
      "first_candle_at","last_candle_at","candle_count","payload_json","payload_sha256","recorded_at")),
    ("tenant_strategy_experiment_locks", "controlador_tenant_strategy_experiment_locks",
     ("experiment_id",), ("tenant_id","subject_id","experiment_id")),
    ("tenant_strategy_trials", "controlador_tenant_strategy_trials",
     ("experiment_id","trial_id"),
     ("tenant_id","subject_id","experiment_id","trial_id","phase","strategy_version","dataset_id",
      "dataset_fingerprint","window_start","window_end","evaluated_at","metrics_json","record_hash")),
    ("tenant_strategy_robustness_assessments", "controlador_tenant_strategy_robustness_assessments",
     ("experiment_id","assessment_id"),
     ("tenant_id","subject_id","experiment_id","assessment_id","payload_json","record_hash","recorded_at")),
    ("tenant_operation_learning_locks", "controlador_tenant_operation_learning_locks",
     (), ("tenant_id","subject_id")),
    ("tenant_operation_learning", "controlador_tenant_operation_learning",
     ("cycle_id",),
     ("tenant_id","subject_id","cycle_id","note_id","reconciliation_state","learning_eligible",
      "payload_json","previous_hash","record_hash","recorded_at")),
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_TIMESTAMP_COLUMNS = {
    "candle_close_at", "observed_at", "valid_until", "candle_open_at",
    "received_at", "first_candle_at", "last_candle_at", "recorded_at",
    "window_start", "window_end", "evaluated_at",
}


def _comparison_value(table: str, column: str, value: Any) -> Any:
    if column in _TIMESTAMP_COLUMNS and value is not None:
        from datetime import datetime, timezone
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if (table, column) == ("tenant_signal_outcomes", "outcome"):
        return None if value is None else bool(value)
    if (table, column) == ("tenant_operation_learning", "learning_eligible"):
        return bool(value)
    return value


class TenantResearchLedgerSQLitePostgresMigrator:
    """Snapshot and import all append-only evidence/research rows for one owner."""

    def __init__(self, sqlite_paths: dict[str, str | Path], connection_factory) -> None:
        required = {"signal_evidence", "market_snapshots", "strategy_trials", "operation_learning"}
        if not isinstance(sqlite_paths, dict) or set(sqlite_paths) != required:
            raise ValueError("sqlite_paths must map all four research domains to their database files")
        self.sqlite_paths = {key: Path(value) for key, value in sqlite_paths.items()}
        if any(not path.is_file() or path.is_symlink() for path in self.sqlite_paths.values()):
            raise ValueError("each research SQLite source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    @staticmethod
    def _read(sources: dict[str, sqlite3.Connection], context: TenantContext) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {}
        for source_table, _, keys, columns in _TABLES:
            source = sources[_SOURCE_DB[source_table]]
            tables = {str(row[0]) for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if source_table not in tables:
                raise ValueError(f"required research source table is missing: {source_table}")
            order = "recorded_at,cycle_id" if source_table == "tenant_operation_learning" else (",".join(keys) if keys else "tenant_id,subject_id")
            rows = source.execute(
                f"SELECT {','.join(columns)} FROM {source_table} "
                "WHERE tenant_id=? AND subject_id=? ORDER BY " + order,
                (context.tenant_id, context.subject_id),
            ).fetchall()
            owner_rows = [
                {column: row[column] for column in columns} for row in rows
            ]
            if source_table == "tenant_operation_learning" and owner_rows:
                by_previous = {}
                roots = []
                for item in owner_rows:
                    previous = item["previous_hash"]
                    if previous is None:
                        roots.append(item)
                    elif previous in by_previous:
                        raise ValueError("operation learning journal has duplicate previous-hash links")
                    by_previous[previous] = item
                if len(roots) != 1:
                    raise ValueError("operation learning journal must have exactly one chain root")
                ordered = []
                current = roots[0]
                while current is not None:
                    ordered.append(current)
                    current = by_previous.get(current["record_hash"])
                if len(ordered) != len(owner_rows):
                    raise ValueError("operation learning journal hash chain is disconnected")
                owner_rows = ordered
            result[source_table] = owner_rows
        return result

    def export_snapshot(self, context: TenantContext, destination: str | Path) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(destination)
        if path.exists() or path.is_symlink():
            raise FileExistsError("snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        sources = {key: sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True) for key, path in self.sqlite_paths.items()}
        try:
            for source in sources.values():
                source.row_factory = sqlite3.Row
                source.execute("BEGIN")
            tables = self._read(sources, trusted)
            for source in sources.values():
                source.rollback()
        finally:
            for source in sources.values():
                source.close()
        payload = {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "tables": tables,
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
            "source_preserved": True, "destructive": False,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("research snapshot checksum or size mismatch")
        payload = json.loads(raw)
        if payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported research snapshot format")
        owner = (trusted.tenant_id, trusted.subject_id)
        if (payload.get("tenant_id"), payload.get("subject_id")) != owner or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != owner:
            raise PermissionError("research snapshot owner mismatch")
        tables = payload.get("tables")
        if not isinstance(tables, dict) or set(tables) != {item[0] for item in _TABLES}:
            raise ValueError("research snapshot table inventory mismatch")
        if manifest.get("row_counts") != {name: len(rows) for name, rows in tables.items()}:
            raise ValueError("research snapshot row counts mismatch")

        connection = self.connection_factory()
        cursor = None
        counts: dict[str, dict[str, int]] = {}
        try:
            cursor = connection.cursor()
            for source_table, target_table, keys, columns in _TABLES:
                rows = tables[source_table]
                if not isinstance(rows, list):
                    raise ValueError(f"invalid row list for {source_table}")
                cursor.execute(
                    f"SELECT {','.join(columns)} FROM {target_table} "
                    "WHERE tenant_id=%s AND subject_id=%s ORDER BY " +
                    (",".join(keys) if keys else "tenant_id,subject_id") + " FOR UPDATE",
                    owner,
                )
                existing_rows = cursor.fetchall()
                existing: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                for row in existing_rows:
                    values = tuple(row)
                    key = tuple(values[columns.index(column)] for column in keys) if keys else owner
                    existing[key] = values
                expected: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                inserted = unchanged = 0
                for item in rows:
                    if not isinstance(item, dict) or set(item) != set(columns):
                        raise ValueError(f"invalid row shape for {source_table}")
                    values = tuple(
                        (None if item[column] is None else bool(item[column]))
                        if (source_table, column) == ("tenant_signal_outcomes", "outcome")
                        else bool(item[column])
                        if (source_table, column) == ("tenant_operation_learning", "learning_eligible")
                        else item[column]
                        for column in columns
                    )
                    key = tuple(item[column] for column in keys) if keys else owner
                    if key in expected:
                        raise ValueError(f"duplicate source key in {source_table}")
                    expected[key] = values
                    current = existing.get(key)
                    if current is not None:
                        normalized_current = tuple(
                            _comparison_value(source_table, column, value)
                            for column, value in zip(columns, current)
                        )
                        normalized_expected = tuple(
                            _comparison_value(source_table, column, value)
                            for column, value in zip(columns, values)
                        )
                        if normalized_current != normalized_expected:
                            raise ValueError(f"immutable research conflict in {source_table}")
                        unchanged += 1
                        continue
                    placeholders = ",".join(["%s"] * len(columns))
                    cursor.execute(
                        f"INSERT INTO {target_table} ({','.join(columns)}) "
                        f"VALUES ({placeholders})",
                        values,
                    )
                    inserted += 1
                if set(existing) - set(expected):
                    raise ValueError(f"target-only owner rows in {source_table}")
                counts[source_table] = {"inserted": inserted, "unchanged": unchanged}
            connection.commit()
            return {
                "status": "IMPORTED", "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id, "tables": counts,
                "reconciliation_passed": True, "transaction_committed": True,
                "source_snapshot_preserved": True, "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
