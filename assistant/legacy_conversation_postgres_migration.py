from __future__ import annotations

"""Explicit, owner-scoped import of legacy assistant conversations into PostgreSQL.

The legacy SQLite store has no tenant column. The operator must bind the legacy
subject digest to exactly one trusted TenantContext; this is appropriate only
for a verified single-user legacy runtime. It must not be used to fan one
legacy identity into multiple tenants.
"""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


_FORMAT = "controlador-assistant-conversations-v1"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _legacy_owner(subject_id: str) -> str:
    return hashlib.sha256(subject_id.strip().casefold().encode("utf-8")).hexdigest()


def _tenant_owner(context: TenantContext) -> str:
    encoded = _canonical([context.tenant_id, context.subject_id])
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _timestamp_key(value: Any) -> str:
    from datetime import datetime, timezone
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


class LegacyAssistantConversationMigrator:
    """Snapshot and import one legacy SQLite subject into one tenant+subject."""

    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("legacy conversation database must be an existing regular file")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    @staticmethod
    def _snapshot_rows(source: sqlite3.Connection, owners: tuple[str, ...]) -> dict[str, Any]:
        tables = {
            str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {"conversations", "messages"}.issubset(tables):
            raise ValueError("legacy assistant conversation schema is incomplete")
        conversations = source.execute(
            "SELECT id,owner,title,updated_at FROM conversations WHERE owner IN (" +
            ",".join("?" for _ in owners) + ") ORDER BY id",
            owners,
        ).fetchall()
        ids = [str(row["id"]) for row in conversations]
        messages: list[dict[str, Any]] = []
        for conversation_id in ids:
            rows = source.execute(
                """SELECT id,conversation_id,role,content,created_at,idempotency_key
                FROM messages WHERE conversation_id=? ORDER BY created_at,id""",
                (conversation_id,),
            ).fetchall()
            messages.extend({key: row[key] for key in (
                "id", "conversation_id", "role", "content", "created_at", "idempotency_key"
            )} for row in rows)
        return {
            "conversations": [
                {key: row[key] for key in ("id", "owner", "title", "updated_at")}
                for row in conversations
            ],
            "messages": messages,
        }

    def export_snapshot(self, context: TenantContext, destination: str | Path) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        destination_path = Path(destination)
        if destination_path.exists() or destination_path.is_symlink():
            raise FileExistsError("snapshot destination already exists")
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
        source.row_factory = sqlite3.Row
        try:
            source.execute("BEGIN")
            rows = self._snapshot_rows(
                source,
                (_legacy_owner(trusted.subject_id), _tenant_owner(trusted)),
            )
            source.rollback()
        finally:
            source.close()
        payload = {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "legacy_owner_sha256": _legacy_owner(trusted.subject_id),
            **rows,
        }
        encoded = _canonical(payload).encode("utf-8")
        with destination_path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "snapshot_sha256": hashlib.sha256(encoded).hexdigest(),
            "snapshot_bytes": len(encoded),
            "conversation_count": len(rows["conversations"]),
            "message_count": len(rows["messages"]),
            "source_preserved": True,
            "destructive": False,
        }

    def import_snapshot(
        self, context: TenantContext, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(snapshot_path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("snapshot must be a regular file")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest.get("snapshot_sha256"):
            raise ValueError("conversation snapshot checksum mismatch")
        if len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("conversation snapshot size mismatch")
        payload = json.loads(raw)
        if payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported conversation snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != (
            trusted.tenant_id, trusted.subject_id
        ) or (manifest.get("tenant_id"), manifest.get("subject_id")) != (
            trusted.tenant_id, trusted.subject_id
        ):
            raise PermissionError("conversation snapshot owner mismatch")
        if payload.get("legacy_owner_sha256") != _legacy_owner(trusted.subject_id):
            raise PermissionError("legacy subject binding mismatch")
        conversations = payload.get("conversations")
        messages = payload.get("messages")
        if not isinstance(conversations, list) or not isinstance(messages, list):
            raise ValueError("conversation snapshot rows are invalid")
        if len(conversations) != manifest.get("conversation_count") or len(messages) != manifest.get("message_count"):
            raise ValueError("conversation snapshot count mismatch")
        conversation_ids = {str(item["id"]) for item in conversations}
        if any(str(item["conversation_id"]) not in conversation_ids for item in messages):
            raise ValueError("snapshot contains orphaned messages")
        owner = _tenant_owner(trusted)
        connection = self.connection_factory()
        cursor = None
        inserted_conversations = 0
        inserted_messages = 0
        unchanged_conversations = 0
        unchanged_messages = 0
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id,title,updated_at FROM controlador_assistant_conversations "
                "WHERE owner=%s ORDER BY id FOR UPDATE", (owner,)
            )
            existing_conversations = {
                str(row[0]): (str(row[1]), row[2]) for row in cursor.fetchall()
            }
            expected_ids = set()
            for item in conversations:
                cid = str(item["id"])
                expected_ids.add(cid)
                existing = existing_conversations.get(cid)
                if existing is not None:
                    if (
                        existing[0] != item["title"]
                        or _timestamp_key(existing[1]) != _timestamp_key(item["updated_at"])
                    ):
                        raise ValueError("conversation conflict: existing metadata differs")
                    unchanged_conversations += 1
                    continue
                cursor.execute(
                    """INSERT INTO controlador_assistant_conversations
                    (id,owner,title,updated_at) VALUES (%s,%s,%s,%s)""",
                    (cid, owner, item["title"], item["updated_at"]),
                )
                inserted_conversations += 1
            if set(existing_conversations) - expected_ids:
                raise ValueError("target contains conversations outside the snapshot owner slice")
            by_conversation: dict[str, list[dict[str, Any]]] = {}
            for item in messages:
                by_conversation.setdefault(str(item["conversation_id"]), []).append(item)
            for cid in sorted(expected_ids):
                cursor.execute(
                    """SELECT role,content,created_at,idempotency_key
                    FROM controlador_assistant_messages WHERE conversation_id=%s
                    ORDER BY created_at,id""", (cid,)
                )
                existing_rows = [
                    (str(r[0]), str(r[1]), r[2], r[3])
                    for r in cursor.fetchall()
                ]
                source_rows = [
                    (str(m["role"]), str(m["content"]), m["created_at"], m["idempotency_key"])
                    for m in by_conversation.get(cid, [])
                ]
                if existing_rows:
                    normalized_existing = [
                        (role, content, _timestamp_key(timestamp), key)
                        for role, content, timestamp, key in existing_rows
                    ]
                    normalized_source = [
                        (role, content, _timestamp_key(timestamp), key)
                        for role, content, timestamp, key in source_rows
                    ]
                    if normalized_existing != normalized_source:
                        raise ValueError("conversation message conflict: target history differs")
                    unchanged_messages += len(source_rows)
                    continue
                for role, content, created_at, key in source_rows:
                    cursor.execute(
                        """INSERT INTO controlador_assistant_messages
                        (conversation_id,role,content,created_at,idempotency_key)
                        VALUES (%s,%s,%s,%s,%s)""",
                        (cid, role, content, created_at, key),
                    )
                    inserted_messages += 1
            connection.commit()
            return {
                "status": "IMPORTED",
                "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id,
                "conversations_inserted": inserted_conversations,
                "conversations_unchanged": unchanged_conversations,
                "messages_inserted": inserted_messages,
                "messages_unchanged": unchanged_messages,
                "reconciliation_passed": True,
                "transaction_committed": True,
                "source_snapshot_preserved": True,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
