from __future__ import annotations

"""Full SQLite -> PostgreSQL migration for the legacy system-level notification queue.

This queue has no tenant or subject columns. It remains system-scoped and is
never assigned to a tenant by inference.
"""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

_FORMAT = "controlador-system-notification-outbox-v1"
_COLUMNS = (
    "idempotency_key", "payload_json", "status", "attempts", "available_at",
    "lease_until", "lease_token", "created_at", "delivered_at", "last_error",
)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class NotificationOutboxSQLitePostgresMigrator:
    def __init__(self, sqlite_path: str | Path, connection_factory) -> None:
        self.sqlite_path = Path(sqlite_path)
        if not self.sqlite_path.is_file() or self.sqlite_path.is_symlink():
            raise ValueError("system notification SQLite source must be an existing regular file")
        if not callable(connection_factory):
            raise ValueError("PostgreSQL connection factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory

    def export_snapshot(self, destination: str | Path) -> dict[str, Any]:
        target = Path(destination)
        if target.exists() or target.is_symlink():
            raise FileExistsError("system notification snapshot destination already exists")
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(
            f"file:{self.sqlite_path.resolve().as_posix()}?mode=ro", uri=True
        )
        source.row_factory = sqlite3.Row
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("system notification SQLite integrity check failed")
            source.execute("BEGIN")
            tables = {
                str(row[0]) for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "notification_outbox" not in tables:
                raise ValueError("notification_outbox table is missing")
            raw_rows = source.execute(
                f"SELECT {','.join(_COLUMNS)} FROM notification_outbox "
                "ORDER BY created_at,idempotency_key"
            ).fetchall()
            rows = []
            inflight_requeued = 0
            for row in raw_rows:
                item = {column: row[column] for column in _COLUMNS}
                item["payload_json"] = json.loads(item["payload_json"])
                # A lease belongs to the old process. Requeue in-flight work
                # while preserving attempts, availability and diagnostic state.
                if item["status"] == "IN_FLIGHT":
                    item["status"] = "PENDING"
                    item["lease_until"] = None
                    item["lease_token"] = None
                    inflight_requeued += 1
                rows.append(item)
            source.rollback()
        finally:
            source.close()
        payload = {
            "format": _FORMAT,
            "scope": "SYSTEM_GLOBAL",
            "rows": rows,
            "inflight_requeued": inflight_requeued,
        }
        encoded = _canonical(payload).encode("utf-8")
        with target.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
        return {
            "format": _FORMAT,
            "scope": "SYSTEM_GLOBAL",
            "row_count": len(rows),
            "inflight_requeued": inflight_requeued,
            "rows_sha256": _digest(_canonical(rows).encode("utf-8")),
            "snapshot_sha256": _digest(encoded),
            "snapshot_bytes": len(encoded),
            "source_preserved": True,
            "tenant_assignment": False,
        }

    def import_snapshot(
        self, snapshot_path: str | Path, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        snapshot = Path(snapshot_path)
        if not snapshot.is_file() or snapshot.is_symlink():
            raise ValueError("system notification snapshot must be a regular file")
        raw = snapshot.read_bytes()
        if _digest(raw) != manifest.get("snapshot_sha256") or len(raw) != manifest.get("snapshot_bytes"):
            raise ValueError("system notification snapshot checksum or size mismatch")
        payload = json.loads(raw)
        if (
            not isinstance(payload, dict)
            or payload.get("format") != _FORMAT
            or payload.get("scope") != "SYSTEM_GLOBAL"
            or manifest.get("format") != _FORMAT
            or manifest.get("scope") != "SYSTEM_GLOBAL"
        ):
            raise ValueError("unsupported system notification snapshot format")
        rows = payload.get("rows")
        if not isinstance(rows, list) or len(rows) != manifest.get("row_count"):
            raise ValueError("system notification row count mismatch")
        if _digest(_canonical(rows).encode("utf-8")) != manifest.get("rows_sha256"):
            raise ValueError("system notification row digest mismatch")

        connection = self.connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT {','.join(_COLUMNS)} FROM controlador_system_notification_outbox "
                "ORDER BY created_at,idempotency_key FOR UPDATE"
            )
            existing = {}
            for row in cursor.fetchall():
                values = list(row)
                if isinstance(values[1], str):
                    values[1] = json.loads(values[1])
                existing[str(values[0])] = tuple(values)
            expected = {}
            inserted = unchanged = 0
            for item in rows:
                if not isinstance(item, dict) or set(item) != set(_COLUMNS):
                    raise ValueError("invalid system notification row shape")
                key = item["idempotency_key"]
                if not isinstance(key, str) or not key:
                    raise ValueError("system notification idempotency key is invalid")
                if item["status"] not in {"PENDING", "IN_FLIGHT", "DELIVERED", "DEAD"}:
                    raise ValueError("system notification status is invalid")
                if isinstance(item["attempts"], bool) or not isinstance(item["attempts"], int) or item["attempts"] < 0:
                    raise ValueError("system notification attempts are invalid")
                if item["status"] == "IN_FLIGHT" and (
                    item["lease_until"] is None or not item["lease_token"]
                ):
                    raise ValueError("in-flight system notification has no valid lease")
                values = tuple(item[column] for column in _COLUMNS)
                if key in expected:
                    raise ValueError("duplicate system notification key")
                expected[key] = values
                current = existing.get(key)
                if current is not None:
                    if current != values:
                        raise ValueError("system notification conflict")
                    unchanged += 1
                    continue
                placeholders = ["%s"] * len(_COLUMNS)
                placeholders[_COLUMNS.index("payload_json")] = "%s::jsonb"
                cursor.execute(
                    f"INSERT INTO controlador_system_notification_outbox ({','.join(_COLUMNS)}) "
                    f"VALUES ({','.join(placeholders)})",
                    values[:1] + (_canonical(item["payload_json"]),) + values[2:],
                )
                inserted += 1
            if set(existing) - set(expected):
                raise ValueError("target-only system notification rows")
            connection.commit()
            return {
                "status": "IMPORTED",
                "scope": "SYSTEM_GLOBAL",
                "inserted": inserted,
                "unchanged": unchanged,
                "inflight_requeued": int(payload.get("inflight_requeued", 0)),
                "reconciliation_passed": True,
                "transaction_committed": True,
                "source_preserved": True,
                "tenant_assignment": False,
                "execution_authorized": False,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
