from __future__ import annotations

"""Explicit single-user legacy ecosystem state -> tenant-scoped PostgreSQL migration."""

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_FORMAT = "controlador-ecosystem-state-migration-v1"
_SOURCE_TABLE = "ecosystem_state"
_KEYS = ("preferences", "notifications")
_TARGET_KEYS = {"preferences": "ecosystem:preferences", "notifications": "ecosystem:notifications"}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EcosystemStateSQLitePostgresMigrator:
    """Requires explicit operator confirmation because the SQLite source has no owner columns."""

    def __init__(
        self, sqlite_path: str | Path, connection_factory, *,
        legacy_single_user_confirmed: bool = False,
    ) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("ecosystem state SQLite source must be an existing regular file")
        if legacy_single_user_confirmed is not True:
            raise PermissionError("legacy single-user ownership must be explicitly confirmed")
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
            raise FileExistsError("ecosystem state snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("ecosystem state SQLite integrity check failed")
            tables = {str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if _SOURCE_TABLE not in tables:
                raise ValueError("ecosystem state source table is missing")
            source.execute("BEGIN")
            rows = source.execute(
                f"SELECT key,value_json FROM {_SOURCE_TABLE} WHERE key IN (?,?) ORDER BY key",
                _KEYS,
            ).fetchall()
            values = {}
            for key, raw_value in rows:
                if key not in _KEYS:
                    continue
                values[key] = json.loads(raw_value)
            source.rollback()
        finally:
            source.close()
        if "preferences" in values and not isinstance(values["preferences"], dict):
            raise ValueError("legacy ecosystem preferences must be an object")
        if "notifications" in values and (
            not isinstance(values["notifications"], list)
            or any(not isinstance(item, dict) for item in values["notifications"])
        ):
            raise ValueError("legacy ecosystem notifications must be a list of objects")
        exported_at = datetime.now(timezone.utc).isoformat()
        payload = {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "exported_at": exported_at,
            "values": values, "legacy_single_user_confirmed": True,
        }
        encoded = _canonical(payload).encode("utf-8")
        with path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "exported_at": exported_at,
            "snapshot_sha256": _digest(encoded), "snapshot_bytes": len(encoded),
            "keys": sorted(values), "source_preserved": True,
            "legacy_single_user_confirmed": True,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("ecosystem state snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("ecosystem state snapshot checksum or size mismatch")
        payload = json.loads(raw)
        owner = (trusted.tenant_id, trusted.subject_id)
        if not isinstance(payload, dict) or payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported ecosystem state snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != owner or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != owner:
            raise PermissionError("ecosystem state snapshot owner mismatch")
        if payload.get("legacy_single_user_confirmed") is not True or manifest.get("legacy_single_user_confirmed") is not True:
            raise PermissionError("legacy single-user ownership confirmation is required")
        values = payload.get("values")
        if not isinstance(values, dict) or not set(values).issubset(set(_KEYS)):
            raise ValueError("ecosystem state snapshot key inventory mismatch")
        if manifest.get("keys") != sorted(values):
            raise ValueError("ecosystem state snapshot manifest key mismatch")
        if "preferences" in values and not isinstance(values["preferences"], dict):
            raise ValueError("ecosystem preferences must be an object")
        if "notifications" in values and (
            not isinstance(values["notifications"], list)
            or any(not isinstance(item, dict) for item in values["notifications"])
        ):
            raise ValueError("ecosystem notifications must be a list of objects")

        connection = self.connection_factory()
        cursor = None
        inserted = unchanged = 0
        try:
            cursor = connection.cursor()
            target_keys = [_TARGET_KEYS[key] for key in values]
            if target_keys:
                cursor.execute(
                    "SELECT key,value_json,updated_at FROM controlador_tenant_state "
                    "WHERE tenant_id=%s AND subject_id=%s AND key = ANY(%s) ORDER BY key FOR UPDATE",
                    (trusted.tenant_id, trusted.subject_id, target_keys),
                )
            else:
                cursor.execute("SELECT key,value_json,updated_at FROM controlador_tenant_state WHERE 1=0")
            existing = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
            expected_keys = set(target_keys)
            exported_at = payload["exported_at"]
            for key, value in values.items():
                target_key = _TARGET_KEYS[key]
                current = existing.get(target_key)
                if current is not None:
                    current_value = current[0]
                    if isinstance(current_value, str):
                        current_value = json.loads(current_value)
                    if current_value != value or current[1].isoformat() != datetime.fromisoformat(exported_at).isoformat():
                        raise ValueError(f"ecosystem state conflict for {key}")
                    unchanged += 1
                    continue
                cursor.execute(
                    "INSERT INTO controlador_tenant_state (tenant_id,subject_id,key,value_json,updated_at) "
                    "VALUES (%s,%s,%s,%s::jsonb,%s)",
                    (trusted.tenant_id, trusted.subject_id, target_key,
                     _canonical(value), exported_at),
                )
                inserted += 1
            if set(existing) - expected_keys:
                raise ValueError("target contains ecosystem state keys absent from snapshot")
            connection.commit()
            return {
                "status": "IMPORTED", "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id, "inserted": inserted,
                "unchanged": unchanged, "reconciliation_passed": True,
                "transaction_committed": True, "source_preserved": True,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
