"""Read-only, deterministic export for the SQLite tenant-state key/value store."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


FORMAT_VERSION = "controlador-tenant-state-snapshot-v1"


class TenantStateSnapshotError(RuntimeError):
    pass


def _reject_constant(value: str):
    raise TenantStateSnapshotError(f"JSON não finito na origem: {value}")


def _validate_identity(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise TenantStateSnapshotError(f"{field} ausente ou inválido")
    return value


def _validate_json(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise TenantStateSnapshotError("valor JSON numérico não finito")
    if isinstance(value, dict):
        return {str(key): _validate_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_validate_json(item) for item in value]
    return value


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise TenantStateSnapshotError("snapshot contém valor não serializável") from exc


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _updated_at(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TenantStateSnapshotError("updated_at ausente ou inválido")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise TenantStateSnapshotError("updated_at não é timestamp ISO válido") from exc
    if parsed.tzinfo is None:
        # SQLite CURRENT_TIMESTAMP stores UTC without an explicit suffix.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def export_tenant_state_database(database_path: str | Path) -> dict[str, Any]:
    """Export the complete scoped tenant_state table without modifying SQLite."""
    path = Path(database_path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise TenantStateSnapshotError("banco tenant-state ausente ou link simbólico")
    resolved = path.resolve(strict=True)
    db = sqlite3.connect(f"file:{resolved.as_posix()}?mode=ro", uri=True, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        integrity = [row[0] for row in db.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            raise TenantStateSnapshotError("integrity_check do tenant-state falhou")
        names = {
            row["name"] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "tenant_state_legacy_unscoped" in names:
            raise TenantStateSnapshotError(
                "tenant_state_legacy_unscoped exige revisão manual; exportação automática bloqueada"
            )
        if "tenant_state" not in names:
            raise TenantStateSnapshotError("tabela tenant_state ausente")

        info = db.execute('PRAGMA table_info("tenant_state")').fetchall()
        columns = [row["name"] for row in info]
        primary_key = [
            row["name"] for row in sorted(info, key=lambda item: item["pk"]) if row["pk"]
        ]
        if set(columns) != {"tenant_id", "subject_id", "key", "value_json", "updated_at"}:
            raise TenantStateSnapshotError("colunas tenant_state incompatíveis")
        if primary_key != ["tenant_id", "subject_id", "key"]:
            raise TenantStateSnapshotError("chave primária tenant_state incompatível")
        indexes = db.execute('PRAGMA index_list("tenant_state")').fetchall()
        index_valid = False
        for index in indexes:
            if index["name"] != "idx_tenant_state_updated":
                continue
            index_columns = [
                row["name"] for row in db.execute(
                    f'PRAGMA index_info("{index["name"]}")'
                ).fetchall()
            ]
            index_valid = index_columns == ["tenant_id", "subject_id", "updated_at"]
        if not index_valid:
            raise TenantStateSnapshotError("índice tenant_state_updated ausente ou incompatível")

        rows = []
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for raw in db.execute(
            "SELECT tenant_id, subject_id, key, value_json, updated_at "
            "FROM tenant_state ORDER BY tenant_id, subject_id, key"
        ).fetchall():
            tenant_id = _validate_identity(raw["tenant_id"], "tenant_id")
            subject_id = _validate_identity(raw["subject_id"], "subject_id")
            key = raw["key"]
            if not isinstance(key, str) or not key or key != key.strip() or len(key) > 200:
                raise TenantStateSnapshotError("key ausente ou inválida")
            try:
                value = json.loads(raw["value_json"], parse_constant=_reject_constant)
            except (TypeError, json.JSONDecodeError) as exc:
                raise TenantStateSnapshotError("value_json contém JSON inválido") from exc
            row = {
                "tenant_id": tenant_id,
                "subject_id": subject_id,
                "key": key,
                "value": _validate_json(value),
                "updated_at": _updated_at(raw["updated_at"]),
            }
            rows.append(row)
            groups.setdefault((tenant_id, subject_id), []).append(row)

        group_manifest = [
            {
                "tenant_id": tenant_id,
                "subject_id": subject_id,
                "row_count": len(group_rows),
                "rows_sha256": _hash(group_rows),
            }
            for (tenant_id, subject_id), group_rows in sorted(groups.items())
        ]
        manifest = {
            "format_version": FORMAT_VERSION,
            "row_count": len(rows),
            "tenant_subject_count": len(group_manifest),
            "tenant_subjects": group_manifest,
            "rows_sha256": _hash(rows),
        }
        return {
            **manifest,
            "rows": rows,
            "snapshot_sha256": _hash(manifest),
        }
    finally:
        db.rollback()
        db.close()
