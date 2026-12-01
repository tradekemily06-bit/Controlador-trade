from __future__ import annotations

"""Explicit tenant+subject migration for notification inbox and delivery outbox."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


_FORMAT = "controlador-tenant-notification-outbox-v1"
_INBOX_KEY = "ecosystem:notifications"
_OUTBOX_COLUMNS = (
    "notification_id", "payload_json", "status", "attempts", "available_at",
    "lease_until", "lease_token", "created_at", "delivered_at", "last_error",
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


class TenantNotificationOutboxSQLitePostgresMigrator:
    """Snapshot/import one trusted tenant+subject inbox and outbox owner slice."""

    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("tenant SQLite database must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    @staticmethod
    def _read_owner(source: sqlite3.Connection, context: TenantContext) -> dict[str, Any]:
        state_tables = {
            str(row[0]) for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "tenant_state" not in state_tables:
            raise ValueError("tenant_state table is missing")
        state = source.execute(
            """SELECT key,value_json,updated_at FROM tenant_state
            WHERE tenant_id=? AND subject_id=? AND key=?""",
            (context.tenant_id, context.subject_id, _INBOX_KEY),
        ).fetchone()
        inbox = None if state is None else {
            "key": str(state["key"]),
            "value": json.loads(state["value_json"]),
            "updated_at": str(state["updated_at"]),
        }
        outbox: list[dict[str, Any]] = []
        if "tenant_notification_outbox" in state_tables:
            rows = source.execute(
                """SELECT notification_id,payload_json,status,attempts,available_at,
                lease_until,lease_token,created_at,delivered_at,last_error
                FROM tenant_notification_outbox
                WHERE tenant_id=? AND subject_id=? ORDER BY notification_id""",
                (context.tenant_id, context.subject_id),
            ).fetchall()
            for row in rows:
                item = {name: row[name] for name in _OUTBOX_COLUMNS}
                item["payload_json"] = json.loads(item["payload_json"])
                outbox.append(item)
        return {"inbox": inbox, "outbox": outbox}

    def export_snapshot(self, context: TenantContext, destination: str | Path) -> dict[str, Any]:
        trusted = require_tenant_context(context)
        path = Path(destination)
        if path.exists() or path.is_symlink():
            raise FileExistsError("snapshot destination already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True)
        source.row_factory = sqlite3.Row
        try:
            source.execute("BEGIN")
            rows = self._read_owner(source, trusted)
            source.rollback()
        finally:
            source.close()
        payload = {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            **rows,
        }
        encoded = _canonical(payload).encode("utf-8")
        with path.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT,
            "tenant_id": trusted.tenant_id,
            "subject_id": trusted.subject_id,
            "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded),
            "inbox_present": rows["inbox"] is not None,
            "outbox_rows": len(rows["outbox"]),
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
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("notification snapshot checksum or size mismatch")
        payload = json.loads(raw)
        if payload.get("format") != _FORMAT or manifest.get("format") != _FORMAT:
            raise ValueError("unsupported notification snapshot format")
        if (payload.get("tenant_id"), payload.get("subject_id")) != (
            trusted.tenant_id, trusted.subject_id
        ) or (manifest.get("tenant_id"), manifest.get("subject_id")) != (
            trusted.tenant_id, trusted.subject_id
        ):
            raise PermissionError("notification snapshot owner mismatch")
        inbox = payload.get("inbox")
        outbox = payload.get("outbox")
        if inbox is not None and (
            not isinstance(inbox, dict) or inbox.get("key") != _INBOX_KEY
            or not isinstance(inbox.get("value"), list)
        ):
            raise ValueError("notification inbox snapshot is invalid")
        if not isinstance(outbox, list) or len(outbox) != manifest.get("outbox_rows"):
            raise ValueError("notification outbox snapshot is invalid")
        connection = self.connection_factory()
        cursor = None
        inserted_outbox = 0
        unchanged_outbox = 0
        inbox_inserted = False
        inbox_unchanged = False
        try:
            cursor = connection.cursor()
            if inbox is not None:
                cursor.execute(
                    """SELECT value_json,updated_at FROM controlador_tenant_state
                    WHERE tenant_id=%s AND subject_id=%s AND key=%s FOR UPDATE""",
                    (trusted.tenant_id, trusted.subject_id, _INBOX_KEY),
                )
                current = cursor.fetchone()
                if current is None:
                    cursor.execute(
                        """INSERT INTO controlador_tenant_state
                        (tenant_id,subject_id,key,value_json,updated_at)
                        VALUES (%s,%s,%s,%s::jsonb,%s)""",
                        (trusted.tenant_id, trusted.subject_id, _INBOX_KEY,
                         _canonical(inbox["value"]), inbox["updated_at"]),
                    )
                    inbox_inserted = True
                elif _decode_json(current[0]) != inbox["value"]:
                    raise ValueError("notification inbox conflict: target value differs")
                else:
                    inbox_unchanged = True

            cursor.execute(
                """SELECT notification_id,payload_json,status,attempts,available_at,
                lease_until,lease_token,created_at,delivered_at,last_error
                FROM controlador_tenant_notification_outbox
                WHERE tenant_id=%s AND subject_id=%s ORDER BY notification_id FOR UPDATE""",
                (trusted.tenant_id, trusted.subject_id),
            )
            existing = {}
            for row in cursor.fetchall():
                values = list(row)
                values[1] = _decode_json(values[1])
                existing[str(values[0])] = tuple(values)
            expected_ids = set()
            for item in outbox:
                notification_id = str(item["notification_id"])
                expected_ids.add(notification_id)
                expected = tuple(item[name] if name != "payload_json" else item[name] for name in _OUTBOX_COLUMNS)
                current = existing.get(notification_id)
                if current is not None:
                    if current != expected:
                        raise ValueError("notification outbox conflict: existing row differs")
                    unchanged_outbox += 1
                    continue
                cursor.execute(
                    """INSERT INTO controlador_tenant_notification_outbox
                    (tenant_id,subject_id,notification_id,payload_json,status,attempts,
                     available_at,lease_until,lease_token,created_at,delivered_at,last_error)
                    VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (trusted.tenant_id, trusted.subject_id, notification_id,
                     _canonical(item["payload_json"]), item["status"], item["attempts"],
                     item["available_at"], item["lease_until"], item["lease_token"],
                     item["created_at"], item["delivered_at"], item["last_error"]),
                )
                inserted_outbox += 1
            if set(existing) - expected_ids:
                raise ValueError("target contains outbox rows outside the snapshot")
            connection.commit()
            return {
                "status": "IMPORTED",
                "tenant_id": trusted.tenant_id,
                "subject_id": trusted.subject_id,
                "inbox_inserted": inbox_inserted,
                "inbox_unchanged": inbox_unchanged,
                "outbox_inserted": inserted_outbox,
                "outbox_unchanged": unchanged_outbox,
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
