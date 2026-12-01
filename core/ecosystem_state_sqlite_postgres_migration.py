from __future__ import annotations

"""Explicit single-user binding of legacy ecosystem state into one tenant slice."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_FORMAT = "controlador-legacy-ecosystem-state-v1"
_KEYS = {
    "preferences": "ecosystem:preferences",
    "notifications": "ecosystem:notifications",
}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EcosystemStateSQLitePostgresMigrator:
    """Migrate only a verified single-user legacy file to one explicit tenant owner."""

    def __init__(
        self, sqlite_path: str | Path, connection_factory, *,
        legacy_single_user_confirmed: bool = False,
    ) -> None:
        self.sqlite_path = Path(sqlite_path)
        if legacy_single_user_confirmed is not True:
            raise PermissionError("legacy single-user ownership must be explicitly confirmed")
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("legacy ecosystem state source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    def export_snapshot(
        self, trusted_local_context: TenantContext, destination: str | Path
    ) -> dict[str, Any]:
        owner = require_tenant_context(trusted_local_context)
        target = Path(destination)
        if target.exists() or target.is_symlink():
            raise FileExistsError("ecosystem state snapshot destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(
            f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True
        )
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("ecosystem state SQLite integrity check failed")
            source.execute("BEGIN")
            tables = {
                str(row[0]) for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "ecosystem_state" not in tables:
                raise ValueError("ecosystem_state table is missing")
            rows = source.execute(
                "SELECT key,value_json FROM ecosystem_state WHERE key IN (?,?) ORDER BY key",
                ("preferences", "notifications"),
            ).fetchall()
            values = {}
            for key, encoded in rows:
                value = json.loads(encoded)
                if key == "preferences" and not isinstance(value, dict):
                    raise ValueError("legacy preferences must be an object")
                if key == "notifications" and (
                    not isinstance(value, list) or any(not isinstance(item, dict) for item in value)
                ):
                    raise ValueError("legacy notifications must be a list of objects")
                values[_KEYS[key]] = value
            source.rollback()
        finally:
            source.close()
        payload = {
            "format": _FORMAT,
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "legacy_single_user_binding": True,
            "values": values,
        }
        encoded = _canonical(payload).encode("utf-8")
        with target.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT,
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "keys": sorted(values),
            "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded),
            "source_preserved": True,
            "legacy_single_user_binding": True,
        }

    def import_snapshot(
        self,
        trusted_local_context: TenantContext,
        snapshot_path: str | Path,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        owner = require_tenant_context(trusted_local_context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("ecosystem state snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("ecosystem state snapshot checksum or size mismatch")
        payload = json.loads(raw)
        identity = (owner.tenant_id, owner.subject_id)
        if (
            not isinstance(payload, dict)
            or payload.get("format") != _FORMAT
            or payload.get("legacy_single_user_binding") is not True
            or manifest.get("format") != _FORMAT
            or manifest.get("legacy_single_user_binding") is not True
        ):
            raise ValueError("unsupported ecosystem state snapshot")
        if (payload.get("tenant_id"), payload.get("subject_id")) != identity or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != identity:
            raise PermissionError("ecosystem state owner mismatch")
        values = payload.get("values")
        if not isinstance(values, dict) or set(values) - set(_KEYS.values()):
            raise ValueError("ecosystem state key inventory mismatch")
        if sorted(values) != manifest.get("keys"):
            raise ValueError("ecosystem state manifest key mismatch")
        for key, value in values.items():
            if key == _KEYS["preferences"] and not isinstance(value, dict):
                raise ValueError("ecosystem preferences payload must be an object")
            if key == _KEYS["notifications"] and (
                not isinstance(value, list) or any(not isinstance(item, dict) for item in value)
            ):
                raise ValueError("ecosystem notifications payload is invalid")

        connection = self.connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT key,value_json FROM controlador_tenant_state
                WHERE tenant_id=%s AND subject_id=%s AND key = ANY(%s)
                FOR UPDATE
                """,
                (owner.tenant_id, owner.subject_id, list(_KEYS.values())),
            )
            existing = {}
            for key, value in cursor.fetchall():
                if isinstance(value, str):
                    value = json.loads(value)
                existing[str(key)] = value
            inserted = unchanged = 0
            for key, value in values.items():
                if key in existing:
                    if existing[key] != value:
                        raise ValueError("ecosystem state conflict")
                    unchanged += 1
                    continue
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_state
                        (tenant_id,subject_id,key,value_json)
                    VALUES (%s,%s,%s,%s::jsonb)
                    """,
                    (owner.tenant_id, owner.subject_id, key, _canonical(value)),
                )
                inserted += 1
            if set(existing) - set(values):
                raise ValueError("target-only ecosystem state keys")
            connection.commit()
            return {
                "status": "IMPORTED",
                "tenant_id": owner.tenant_id,
                "subject_id": owner.subject_id,
                "inserted": inserted,
                "unchanged": unchanged,
                "reconciliation_passed": True,
                "transaction_committed": True,
                "source_preserved": True,
                "legacy_single_user_binding": True,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
