from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class TenantOperationLearningStore:
    """Append-only tenant journal for post-operation observations.

    Caller-supplied or merely MATCHED results are retained as investigation
    records only. This store never promotes them into training evidence.
    """

    def __init__(self, database_path: str | Path | None = None, *, storage: Any | None = None) -> None:
        if storage is not None:
            if not all(callable(getattr(storage, name, None)) for name in ("initialize_schema", "connect")):
                raise TypeError("operation learning storage adapter is incomplete")
            if database_path is not None:
                raise ValueError("provide either database_path or shared storage, not both")
            self.storage = storage
            self.database_path = None
            self.storage.initialize_schema()
            return
        if database_path is None:
            raise ValueError("database_path is required when no shared storage is injected")
        self.storage = None
        self.database_path = str(database_path)
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS tenant_operation_learning_locks (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS tenant_operation_learning (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    reconciliation_state TEXT NOT NULL,
                    learning_eligible INTEGER NOT NULL CHECK (learning_eligible IN (0, 1)),
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT,
                    record_hash TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id, cycle_id),
                    UNIQUE (tenant_id, subject_id, note_id)
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS idx_tenant_operation_learning_owner_time
                ON tenant_operation_learning (tenant_id, subject_id, recorded_at)
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS tenant_operation_learning_no_update
                BEFORE UPDATE ON tenant_operation_learning
                BEGIN
                    SELECT RAISE(ABORT, 'tenant operation learning records are append-only');
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS tenant_operation_learning_no_delete
                BEFORE DELETE ON tenant_operation_learning
                BEGIN
                    SELECT RAISE(ABORT, 'tenant operation learning records are append-only');
                END
            """)

    def _connect(self):
        if self.storage is not None:
            return self.storage.connect()
        db = sqlite3.connect(self.database_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _required(value: Any, name: str) -> str:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
            raise ValueError(f"{name} must be a non-empty string of at most 200 characters")
        return value.strip()

    @staticmethod
    def _json_value(value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("naive timestamps cannot be persisted")
            return value.astimezone(timezone.utc).isoformat()
        if hasattr(value, "__dataclass_fields__"):
            return {
                key: TenantOperationLearningStore._json_value(item)
                for key, item in value.__dict__.items()
            }
        if isinstance(value, dict):
            return {str(key): TenantOperationLearningStore._json_value(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [TenantOperationLearningStore._json_value(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise ValueError(f"unsupported learning journal value: {type(value).__name__}")

    def record_post_demo_result(self, context: TenantContext, result: Any) -> dict[str, Any]:
        owner = require_tenant_context(context)
        if getattr(result, "execution_authorized", None) is not False:
            raise ValueError("post-demo learning record must have execution authority disabled")
        handoff = getattr(result, "handoff", None)
        outcome = getattr(result, "outcome", None)
        reconciliation = getattr(result, "reconciliation", None)
        if handoff is None or outcome is None or reconciliation is None:
            raise ValueError("complete post-demo learning result is required")
        cycle_id = self._required(getattr(handoff, "cycle_id", None), "cycle_id")
        note = getattr(handoff, "note", None)
        note_id = self._required(getattr(note, "note_id", None), "note_id")
        eligible = getattr(handoff, "learning_eligible", False) is True
        # Only an explicit future provider-authenticated VERIFIED path may be
        # eligible. P49 MATCHED remains caller comparison, never authentication.
        reconciliation_state = getattr(getattr(reconciliation, "state", None), "value", "UNVERIFIED")
        if reconciliation_state != "VERIFIED":
            eligible = False
        if eligible and getattr(handoff, "evidence", None) is None:
            raise ValueError("eligible learning record must carry explicit evidence")
        payload = {
            "cycle_id": cycle_id,
            "note": self._json_value(note),
            "outcome": self._json_value(outcome),
            "reconciliation": self._json_value(reconciliation),
            "learning_eligible": eligible,
            "record_class": "VERIFIED_LEARNING_EVIDENCE" if eligible else "INVESTIGATION_ONLY_UNVERIFIED",
            "execution_authorized": False,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT OR IGNORE INTO tenant_operation_learning_locks
                   (tenant_id, subject_id) VALUES (?, ?)""",
                (owner.tenant_id, owner.subject_id),
            )
            lock_sql = (
                """SELECT subject_id FROM tenant_operation_learning_locks
                   WHERE tenant_id=? AND subject_id=? FOR UPDATE"""
                if self.storage is not None
                else """SELECT subject_id FROM tenant_operation_learning_locks
                        WHERE tenant_id=? AND subject_id=?"""
            )
            db.execute(lock_sql, (owner.tenant_id, owner.subject_id)).fetchone()
            recorded_at = datetime.now(timezone.utc).isoformat()
            existing = db.execute(
                """SELECT payload_json, record_hash FROM tenant_operation_learning
                WHERE tenant_id=? AND subject_id=? AND cycle_id=?""",
                (owner.tenant_id, owner.subject_id, cycle_id),
            ).fetchone()
            if existing is not None:
                if existing["payload_json"] != encoded:
                    raise ValueError("operation learning cycle is immutable and conflicts with existing record")
                return {
                    "status": "IDEMPOTENT_REPLAY",
                    "record_hash": existing["record_hash"],
                    "learning_eligible": False,
                    "execution_authorized": False,
                }
            previous = db.execute(
                (
                    """SELECT record_hash FROM tenant_operation_learning
                    WHERE tenant_id=? AND subject_id=? ORDER BY journal_sequence DESC LIMIT 1"""
                    if self.storage is not None
                    else """SELECT record_hash FROM tenant_operation_learning
                            WHERE tenant_id=? AND subject_id=? ORDER BY rowid DESC LIMIT 1"""
                ),
                (owner.tenant_id, owner.subject_id),
            ).fetchone()
            previous_hash = previous["record_hash"] if previous else None
            digest_input = json.dumps({
                "tenant_id": owner.tenant_id,
                "subject_id": owner.subject_id,
                "previous_hash": previous_hash,
                "payload": payload,
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            record_hash = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
            db.execute(
                """INSERT INTO tenant_operation_learning
                (tenant_id, subject_id, cycle_id, note_id, reconciliation_state,
                 learning_eligible, payload_json, previous_hash, record_hash, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    owner.tenant_id, owner.subject_id, cycle_id, note_id,
                    reconciliation_state, (eligible if self.storage is not None else int(eligible)),
                    encoded, previous_hash,
                    record_hash, recorded_at,
                ),
            )
        return {
            "status": "RECORDED",
            "record_hash": record_hash,
            "learning_eligible": eligible,
            "record_class": payload["record_class"],
            "execution_authorized": False,
        }

    def list_for_owner(self, context: TenantContext, *, limit: int = 100) -> list[dict[str, Any]]:
        owner = require_tenant_context(context)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        with self._connect() as db:
            order_column = "journal_sequence" if self.storage is not None else "rowid"
            all_rows = db.execute(
                f"""SELECT cycle_id, note_id, reconciliation_state, learning_eligible,
                payload_json, previous_hash, record_hash, recorded_at
                FROM tenant_operation_learning
                WHERE tenant_id=? AND subject_id=?
                ORDER BY {order_column} ASC"""",
                (owner.tenant_id, owner.subject_id),
            ).fetchall()
        expected_previous = None
        for row in all_rows:
            payload = json.loads(row["payload_json"])
            metadata_matches = (
                payload.get("cycle_id") == row["cycle_id"]
                and (payload.get("note") or {}).get("note_id") == row["note_id"]
                and (payload.get("reconciliation") or {}).get("state") == row["reconciliation_state"]
                and payload.get("learning_eligible") is bool(row["learning_eligible"])
            )
            digest_input = json.dumps({
                "tenant_id": owner.tenant_id,
                "subject_id": owner.subject_id,
                "previous_hash": expected_previous,
                "payload": payload,
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            expected_hash = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
            if (
                not metadata_matches
                or row["previous_hash"] != expected_previous
                or row["record_hash"] != expected_hash
            ):
                raise RuntimeError("tenant operation learning hash chain integrity check failed")
            expected_previous = row["record_hash"]
        rows = list(reversed(all_rows[-limit:]))
        return [{
            "cycle_id": row["cycle_id"],
            "note_id": row["note_id"],
            "reconciliation_state": row["reconciliation_state"],
            "learning_eligible": bool(row["learning_eligible"]),
            "payload": json.loads(row["payload_json"]),
            "previous_hash": row["previous_hash"],
            "record_hash": row["record_hash"],
            "recorded_at": row["recorded_at"],
            "execution_authorized": False,
        } for row in rows]
