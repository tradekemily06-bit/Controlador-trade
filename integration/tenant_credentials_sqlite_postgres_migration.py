from __future__ import annotations

"""Owner-scoped migration of tenant OAuth/relay/webhook credentials and alerts."""

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


_FORMAT = "controlador-tenant-credentials-v1"
_SOURCE_DB = {
    "tenant_oauth_states": "oauth_state",
    "tenant_oauth_tokens": "oauth_tokens",
    "tenant_mt5_relay_tokens": "mt5_relay",
    "tenant_tradingview_webhook_secrets": "tv_webhook",
    "tenant_tradingview_alert_events": "tv_alerts",
}
_TABLES = (
    ("tenant_oauth_states", "controlador_tenant_oauth_states",
     ("state_hash",),
     ("state_hash","tenant_id","subject_id","connection_id","provider_id","expires_at","consumed_at")),
    ("tenant_oauth_tokens", "controlador_tenant_oauth_tokens",
     ("connection_id",),
     ("tenant_id","subject_id","connection_id","provider_id","key_id","ciphertext_b64",
      "expires_at","scopes_json","updated_at","revoked_at")),
    ("tenant_mt5_relay_tokens", "controlador_tenant_mt5_relay_tokens",
     ("token_hash",),
     ("token_hash","tenant_id","subject_id","connection_id","source_id","created_at","revoked")),
    ("tenant_tradingview_webhook_secrets", "controlador_tenant_tradingview_webhook_secrets",
     ("secret_hash",),
     ("secret_hash","tenant_id","subject_id","connection_id","revoked")),
    ("tenant_tradingview_alert_events", "controlador_tenant_tradingview_alert_events",
     ("connection_id","event_id"),
     ("tenant_id","subject_id","connection_id","event_id","ticker","interval","action",
      "price","fired_at","received_at","payload_json")),
)
_TIMESTAMP_COLUMNS = {"expires_at","consumed_at","updated_at","revoked_at","created_at","fired_at","received_at"}
_BOOL_COLUMNS = {("tenant_mt5_relay_tokens","revoked"),("tenant_tradingview_webhook_secrets","revoked")}
_JSON_COLUMNS = {("tenant_tradingview_alert_events","payload_json")}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _timestamp_key(value: Any) -> str:
    if value is None:
        return ""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _normalize(table: str, column: str, value: Any) -> Any:
    if column in _TIMESTAMP_COLUMNS:
        return None if value is None else _timestamp_key(value)
    if (table, column) in _BOOL_COLUMNS:
        return bool(value)
    if (table, column) in _JSON_COLUMNS:
        return json.loads(value) if isinstance(value, str) else value
    return value


class TenantCredentialsSQLitePostgresMigrator:
    """Migrate five tenant credential/event stores without exposing raw secrets."""

    REQUIRED_SOURCES = {"oauth_state","oauth_tokens","mt5_relay","tv_webhook","tv_alerts"}

    def __init__(self, sqlite_paths: dict[str, str | Path], connection_factory) -> None:
        if not isinstance(sqlite_paths, dict) or set(sqlite_paths) != self.REQUIRED_SOURCES:
            raise ValueError("sqlite_paths must map all five tenant credential stores")
        self.sqlite_paths = {key: Path(value) for key, value in sqlite_paths.items()}
        if any(not path.is_file() or path.is_symlink() for path in self.sqlite_paths.values()):
            raise ValueError("each credential SQLite source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    @staticmethod
    def _read_owner(sources: dict[str, sqlite3.Connection], context: TenantContext, now: str):
        result: dict[str, list[dict[str, Any]]] = {}
        for source_table, _, _, columns in _TABLES:
            source = sources[_SOURCE_DB[source_table]]
            tables = {str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if source_table not in tables:
                raise ValueError(f"required credential source table missing: {source_table}")
            rows = source.execute(
                f"SELECT {','.join(columns)} FROM {source_table} "
                "WHERE tenant_id=? AND subject_id=?",
                (context.tenant_id, context.subject_id),
            ).fetchall()
            selected = []
            for row in rows:
                item = {column: row[column] for column in columns}
                if source_table == "tenant_oauth_states":
                    if item["consumed_at"] is not None:
                        continue
                    if _timestamp_key(item["expires_at"]) <= _timestamp_key(now):
                        continue
                selected.append(item)
            result[source_table] = sorted(
                selected,
                key=lambda item: tuple(str(item[column]) for column in next(
                    config[2] for config in _TABLES if config[0] == source_table
                )),
            )
        return result

    def export_snapshot(
        self, context: TenantContext, destination: str | Path, *, now: str | None = None
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        exported_at = now or datetime.now(timezone.utc).isoformat()
        path = Path(destination)
        if path.exists() or path.is_symlink():
            raise FileExistsError("credential snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        sources = {
            key: sqlite3.connect(f"file:{value.resolve().as_posix()}?mode=ro", uri=True)
            for key, value in self.sqlite_paths.items()
        }
        try:
            for source in sources.values():
                source.row_factory = sqlite3.Row
                source.execute("BEGIN")
            tables = self._read_owner(sources, trusted, exported_at)
            for source in sources.values():
                source.rollback()
        finally:
            for source in sources.values():
                source.close()
        payload = {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "exported_at": exported_at,
            "tables": tables,
        }
        encoded = _canonical(payload).encode("utf-8")
        with path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "exported_at": exported_at,
            "snapshot_sha256": _digest(encoded), "snapshot_bytes": len(encoded),
            "row_counts": {name: len(rows) for name, rows in tables.items()},
            "ciphertext_copied_without_decryption": True,
            "raw_secrets_exported": False, "source_preserved": True,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any],
        *, now: str | None = None,
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("credential snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("credential snapshot checksum or size mismatch")
        payload = json.loads(raw)
        owner = (trusted.tenant_id, trusted.subject_id)
        if payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported credential snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != owner or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != owner:
            raise PermissionError("credential snapshot owner mismatch")
        tables = payload.get("tables")
        if not isinstance(tables, dict) or set(tables) != {item[0] for item in _TABLES}:
            raise ValueError("credential snapshot table inventory mismatch")
        counts = {name: len(rows) for name, rows in tables.items()}
        if manifest.get("row_counts") != counts:
            raise ValueError("credential snapshot row counts mismatch")
        current_time = now or datetime.now(timezone.utc).isoformat()
        for item in tables["tenant_oauth_states"]:
            if _timestamp_key(item["expires_at"]) <= _timestamp_key(current_time):
                raise ValueError("OAuth state expired after export; re-export the snapshot")

        connection = self.connection_factory()
        cursor = None
        result: dict[str, dict[str, int]] = {}
        try:
            cursor = connection.cursor()
            for source_table, target_table, keys, columns in _TABLES:
                rows = tables[source_table]
                cursor.execute(
                    f"SELECT {','.join(columns)} FROM {target_table} "
                    "WHERE tenant_id=%s AND subject_id=%s ORDER BY " +
                    ",".join(keys) + " FOR UPDATE",
                    owner,
                )
                existing_rows = cursor.fetchall()
                existing = {}
                for row in existing_rows:
                    values = tuple(row)
                    key = tuple(values[columns.index(column)] for column in keys)
                    existing[key] = values
                expected = {}
                inserted = unchanged = 0
                for item in rows:
                    if not isinstance(item, dict) or set(item) != set(columns):
                        raise ValueError(f"invalid credential row shape: {source_table}")
                    if (item["tenant_id"], item["subject_id"]) != owner:
                        raise PermissionError("credential row owner mismatch")
                    key = tuple(item[column] for column in keys)
                    if key in expected:
                        raise ValueError(f"duplicate credential key: {source_table}")
                    values = tuple(
                        bool(item[column]) if (source_table, column) in _BOOL_COLUMNS
                        else item[column]
                        for column in columns
                    )
                    expected[key] = values
                    current = existing.get(key)
                    if current is not None:
                        left = tuple(_normalize(source_table, col, value) for col, value in zip(columns, current))
                        right = tuple(_normalize(source_table, col, value) for col, value in zip(columns, values))
                        if left != right:
                            raise ValueError(f"credential conflict in {source_table}")
                        unchanged += 1
                        continue
                    placeholders = []
                    for column in columns:
                        placeholders.append("%s::jsonb" if (source_table, column) in _JSON_COLUMNS else "%s")
                    cursor.execute(
                        f"INSERT INTO {target_table} ({','.join(columns)}) "
                        f"VALUES ({','.join(placeholders)})",
                        values,
                    )
                    inserted += 1
                if set(existing) - set(expected):
                    raise ValueError(f"target-only owner rows in {source_table}")
                result[source_table] = {"inserted": inserted, "unchanged": unchanged}
            connection.commit()
            return {
                "status": "IMPORTED", "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id, "tables": result,
                "reconciliation_passed": True, "transaction_committed": True,
                "source_preserved": True, "raw_secrets_exported": False,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
