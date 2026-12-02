from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from analysis.news_evidence_corroboration import NewsEvidenceRecord, _aware_timestamp
from security.postgres_tenant_storage import PostgresTenantStorage


class PostgresNewsEvidenceStore:
    """Append-only PostgreSQL news evidence store for one explicit tenant owner."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        tenant_id: str,
        subject_id: str,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        if getattr(connection_factory, "backup_restore_verified", False) is not True:
            raise RuntimeError("backup/restore attestation is required for shared public news evidence")
        for value, field in ((tenant_id, "tenant_id"), (subject_id, "subject_id")):
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError(f"{field} must be a non-empty canonical string")
            if len(value) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError(f"{field} is invalid")
        self.connection_factory = connection_factory
        self.tenant_id = tenant_id
        self.subject_id = subject_id
        self.database_path = None
        self._ready = False

    def initialize_schema(self) -> None:
        PostgresTenantStorage(self.connection_factory).initialize_schema()
        self._ready = True

    @staticmethod
    def _decode_record(payload: Any) -> NewsEvidenceRecord:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise ValueError("stored news evidence payload must be an object")
        published = payload.get("published_at")
        ingested = _aware_timestamp(payload["ingested_at"], "ingested_at")
        published_at = None if published is None else _aware_timestamp(published, "published_at")
        return NewsEvidenceRecord(
            evidence_id=payload["evidence_id"],
            source_id=payload["source_id"],
            source_tier=payload["source_tier"],
            source_host=payload["source_host"],
            title=payload["title"],
            url=payload["url"],
            published_at=published_at,
            ingested_at=ingested,
            event_categories=tuple(payload["event_categories"]),
            affected_assets=tuple(payload["affected_assets"]),
            fingerprint=payload["fingerprint"],
            fact_status=payload["fact_status"],
            corroboration_status=payload["corroboration_status"],
            corroborating_source_ids=tuple(payload["corroborating_source_ids"]),
            limitations=tuple(payload["limitations"]),
            summary=payload.get("summary"),
        )

    def _connect(self):
        if not self._ready:
            raise RuntimeError("PostgreSQL news evidence schema has not been initialized")
        return self.connection_factory()

    def append(self, record: NewsEvidenceRecord) -> bool:
        if not isinstance(record, NewsEvidenceRecord):
            raise ValueError("record must be NewsEvidenceRecord")
        encoded = json.dumps(
            record.to_dict(), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO controlador_tenant_news_evidence
                    (tenant_id, subject_id, evidence_id, source_id, fingerprint,
                     published_at, ingested_at, payload_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT DO NOTHING
                """,
                (
                    self.tenant_id, self.subject_id, record.evidence_id,
                    record.source_id, record.fingerprint,
                    record.published_at, record.ingested_at, encoded,
                ),
            )
            inserted = cursor.rowcount == 1
            connection.commit()
            return inserted
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def load(
        self,
        *,
        since: datetime | None = None,
        limit: int = 5000,
    ) -> list[NewsEvidenceRecord]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50000:
            raise ValueError("news evidence load limit must be between 1 and 50000")
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            if since is None:
                cursor.execute(
                    """
                    SELECT payload_json FROM controlador_tenant_news_evidence
                    WHERE tenant_id=%s AND subject_id=%s
                    ORDER BY ingested_at DESC, evidence_id DESC LIMIT %s
                    """,
                    (self.tenant_id, self.subject_id, limit),
                )
            else:
                cutoff = _aware_timestamp(since, "since")
                cursor.execute(
                    """
                    SELECT payload_json FROM controlador_tenant_news_evidence
                    WHERE tenant_id=%s AND subject_id=%s
                      AND COALESCE(published_at, ingested_at) >= %s
                    ORDER BY ingested_at DESC, evidence_id DESC LIMIT %s
                    """,
                    (self.tenant_id, self.subject_id, cutoff, limit),
                )
            rows = cursor.fetchall()
            records = [self._decode_record(row[0]) for row in rows]
            records.reverse()
            return records
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
