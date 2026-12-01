from __future__ import annotations

"""Tenant-scoped append-only SQLite -> PostgreSQL news evidence migration."""

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_FORMAT = "controlador-tenant-news-evidence-migration-v1"
_TABLE = "tenant_news_evidence"
_TARGET = "controlador_tenant_news_evidence"
_COLUMNS = (
    "tenant_id","subject_id","evidence_id","source_id","fingerprint",
    "published_at","ingested_at","payload_json",
)
_KEY = ("evidence_id",)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _timestamp_key(value: Any) -> str | None:
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("news evidence timestamps must be timezone-aware")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _normalize(column: str, value: Any) -> Any:
    if column in {"published_at","ingested_at"}:
        return _timestamp_key(value)
    if column == "payload_json":
        return json.loads(value) if isinstance(value, str) else value
    return value


class TenantNewsEvidenceSQLitePostgresMigrator:
    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("news evidence SQLite source must be an existing regular file")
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
            raise FileExistsError("news evidence snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
        source.row_factory = sqlite3.Row
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("news evidence SQLite integrity check failed")
            tables = {str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if _TABLE not in tables:
                raise ValueError("news evidence source table is missing")
            source.execute("BEGIN")
            rows = source.execute(
                f"SELECT {','.join(_COLUMNS)} FROM {_TABLE} "
                "WHERE tenant_id=? AND subject_id=? ORDER BY evidence_id",
                (trusted.tenant_id, trusted.subject_id),
            ).fetchall()
            evidence = [{column: row[column] for column in _COLUMNS} for row in rows]
            source.rollback()
        finally:
            source.close()
        payload = {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "evidence": evidence,
        }
        encoded = _canonical(payload).encode("utf-8")
        with path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT, "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id, "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded), "evidence_count": len(evidence),
            "source_preserved": True, "append_only": True,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("news evidence snapshot must be a regular file")
        raw = path.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("news evidence snapshot checksum or size mismatch")
        payload = json.loads(raw)
        owner = (trusted.tenant_id, trusted.subject_id)
        if not isinstance(payload, dict) or payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported news evidence snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != owner or (
            manifest.get("tenant_id"), manifest.get("subject_id")
        ) != owner:
            raise PermissionError("news evidence snapshot owner mismatch")
        rows = payload.get("evidence")
        if not isinstance(rows, list) or len(rows) != manifest.get("evidence_count"):
            raise ValueError("news evidence snapshot count mismatch")
        expected: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        for item in rows:
            if not isinstance(item, dict) or set(item) != set(_COLUMNS):
                raise ValueError("invalid news evidence row shape")
            if (item["tenant_id"], item["subject_id"]) != owner:
                raise PermissionError("news evidence row owner mismatch")
            body = item["payload_json"]
            decoded = json.loads(body) if isinstance(body, str) else body
            if not isinstance(decoded, dict) or (
                decoded.get("evidence_id"), decoded.get("source_id"), decoded.get("fingerprint")
            ) != (item["evidence_id"], item["source_id"], item["fingerprint"]):
                raise ValueError("news evidence payload identity mismatch")
            key = (item["evidence_id"],)
            if key in expected:
                raise ValueError("duplicate news evidence key")
            expected[key] = tuple(item[column] for column in _COLUMNS)

        connection = self.connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT {','.join(_COLUMNS)} FROM {_TARGET} "
                "WHERE tenant_id=%s AND subject_id=%s ORDER BY evidence_id FOR UPDATE",
                owner,
            )
            existing_rows = cursor.fetchall()
            existing = {(row[2],): tuple(row) for row in existing_rows}
            inserted = unchanged = 0
            for item in rows:
                key = (item["evidence_id"],)
                values = tuple(item[column] for column in _COLUMNS)
                current = existing.get(key)
                if current is not None:
                    left = tuple(_normalize(column, value) for column, value in zip(_COLUMNS, current))
                    right = tuple(_normalize(column, value) for column, value in zip(_COLUMNS, values))
                    if left != right:
                        raise ValueError("news evidence conflict")
                    unchanged += 1
                    continue
                cursor.execute(
                    f"INSERT INTO {_TARGET} ({','.join(_COLUMNS)}) "
                    f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                    values,
                )
                inserted += 1
            if set(existing) - set(expected):
                raise ValueError("target contains news evidence absent from snapshot")
            connection.commit()
            return {
                "status": "IMPORTED", "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id, "inserted": inserted,
                "unchanged": unchanged, "reconciliation_passed": True,
                "transaction_committed": True, "source_preserved": True,
                "append_only": True, "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
