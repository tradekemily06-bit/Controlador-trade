from __future__ import annotations

"""Owner-scoped migration of append-only SQLite news evidence into PostgreSQL."""

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_FORMAT = "controlador-tenant-news-evidence-v1"
_COLUMNS = (
    "tenant_id", "subject_id", "evidence_id", "source_id", "fingerprint",
    "published_at", "ingested_at", "payload_json",
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _timestamp(value: Any) -> str | None:
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


class NewsEvidenceSQLitePostgresMigrator:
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
        target = Path(destination)
        if target.exists() or target.is_symlink():
            raise FileExistsError("news evidence snapshot destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(
            f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True
        )
        source.row_factory = sqlite3.Row
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("news evidence SQLite integrity check failed")
            source.execute("BEGIN")
            tables = {
                str(row[0]) for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "tenant_news_evidence" not in tables:
                raise ValueError("tenant_news_evidence table is missing")
            rows = source.execute(
                """
                SELECT tenant_id,subject_id,evidence_id,source_id,fingerprint,
                       published_at,ingested_at,payload_json
                FROM tenant_news_evidence
                WHERE tenant_id=? AND subject_id=?
                ORDER BY ingested_at,evidence_id
                """,
                (trusted.tenant_id, trusted.subject_id),
            ).fetchall()
            records = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                records.append({
                    "tenant_id": str(row["tenant_id"]),
                    "subject_id": str(row["subject_id"]),
                    "evidence_id": str(row["evidence_id"]),
                    "source_id": str(row["source_id"]),
                    "fingerprint": str(row["fingerprint"]),
                    "published_at": _timestamp(row["published_at"]),
                    "ingested_at": _timestamp(row["ingested_at"]),
                    "payload_json": payload,
                })
            source.rollback()
        finally:
            source.close()

        payload = {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "records": records,
        }
        encoded = _canonical(payload).encode("utf-8")
        with target.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "record_count": len(records),
            "records_sha256": _digest(_canonical(records).encode("utf-8")),
            "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded),
            "source_preserved": True,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        snapshot = Path(snapshot_path)
        if not snapshot.is_file() or snapshot.is_symlink():
            raise ValueError("news evidence snapshot must be a regular file")
        raw = snapshot.read_bytes()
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
        records = payload.get("records")
        if not isinstance(records, list) or len(records) != manifest.get("record_count"):
            raise ValueError("news evidence record count mismatch")
        if _digest(_canonical(records).encode("utf-8")) != manifest.get("records_sha256"):
            raise ValueError("news evidence record digest mismatch")

        connection = self.connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT evidence_id,source_id,fingerprint,published_at,ingested_at,payload_json
                FROM controlador_tenant_news_evidence
                WHERE tenant_id=%s AND subject_id=%s
                ORDER BY ingested_at,evidence_id FOR UPDATE
                """,
                owner,
            )
            existing = {}
            for row in cursor.fetchall():
                payload_json = row[5]
                if isinstance(payload_json, str):
                    payload_json = json.loads(payload_json)
                existing[str(row[0])] = (
                    str(row[1]), str(row[2]), _timestamp(row[3]), _timestamp(row[4]), payload_json
                )
            expected = {}
            inserted = unchanged = 0
            for record in records:
                if not isinstance(record, dict) or set(record) != set(_COLUMNS):
                    raise ValueError("invalid news evidence row shape")
                if (record["tenant_id"], record["subject_id"]) != owner:
                    raise PermissionError("news evidence row owner mismatch")
                evidence_id = record["evidence_id"]
                if not isinstance(evidence_id, str) or not evidence_id:
                    raise ValueError("news evidence identifier is invalid")
                comparison = (
                    record["source_id"], record["fingerprint"],
                    _timestamp(record["published_at"]), _timestamp(record["ingested_at"]),
                    record["payload_json"],
                )
                if evidence_id in expected:
                    raise ValueError("duplicate news evidence identifier")
                expected[evidence_id] = comparison
                current = existing.get(evidence_id)
                if current is not None:
                    if current != comparison:
                        raise ValueError("news evidence conflict")
                    unchanged += 1
                    continue
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_news_evidence
                        (tenant_id,subject_id,evidence_id,source_id,fingerprint,
                         published_at,ingested_at,payload_json)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                    """,
                    (
                        record["tenant_id"], record["subject_id"], evidence_id,
                        record["source_id"], record["fingerprint"],
                        record["published_at"], record["ingested_at"],
                        _canonical(record["payload_json"]),
                    ),
                )
                inserted += 1
            if set(existing) - set(expected):
                raise ValueError("target-only news evidence rows")
            connection.commit()
            return {
                "status": "IMPORTED",
                "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id,
                "records_inserted": inserted,
                "records_unchanged": unchanged,
                "reconciliation_passed": True,
                "transaction_committed": True,
                "source_preserved": True,
                "append_only_preserved": True,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
