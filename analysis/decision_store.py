from __future__ import annotations

import os
import sqlite3
from dataclasses import fields
from pathlib import Path
from threading import Lock

from analysis.decision_record import DecisionRecord


class DecisionStore:
    """Optional SQLite persistence for the learning/decision memory.

    Local mode remains fail-soft for backward compatibility. Deployments can
    opt into fail-closed behavior with CONTROLADOR_DECISION_STORE_FAIL_CLOSED=1
    so storage errors are surfaced instead of silently losing decisions.
    This SQLite store is not a substitute for the planned remote PostgreSQL
    persistence adapter.
    """

    _COLUMNS = tuple(field.name for field in fields(DecisionRecord))

    def __init__(self, database_path: str | None = None, *, fail_on_error: bool | None = None) -> None:
        self.database_path = database_path if database_path is not None else os.environ.get("CONTROLADOR_DECISION_DB")
        if fail_on_error is None:
            fail_on_error = os.environ.get("CONTROLADOR_DECISION_STORE_FAIL_CLOSED", "").strip().lower() in {"1", "true", "yes"}
        self.fail_on_error = fail_on_error
        self._lock = Lock()
        if not self.database_path and self.fail_on_error:
            raise RuntimeError("DecisionStore exige CONTROLADOR_DECISION_DB no modo fail-closed")
        if self.database_path:
            self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path or ":memory:", timeout=5)

    def _storage_error(self, operation: str, exc: Exception) -> None:
        if self.fail_on_error:
            raise RuntimeError(f"Falha de persistência no DecisionStore durante {operation}") from exc

    def _initialize(self) -> None:
        try:
            path = Path(self.database_path or "")
            if path.parent != Path("."):
                path.parent.mkdir(parents=True, exist_ok=True)
            columns = ", ".join([
                "decision_id TEXT PRIMARY KEY", "created_at TEXT NOT NULL", "symbol TEXT",
                "timeframe TEXT", "signal TEXT NOT NULL", "score REAL NOT NULL",
                "confirmed INTEGER NOT NULL", "reason TEXT NOT NULL",
                "execution_allowed INTEGER NOT NULL", "outcome TEXT",
            ])
            with self._lock, self._connect() as connection:
                connection.execute(f"CREATE TABLE IF NOT EXISTS decisions ({columns})")
                columns_existing = {row[1] for row in connection.execute("PRAGMA table_info(decisions)").fetchall()}
                if "outcome_source" not in columns_existing:
                    connection.execute("ALTER TABLE decisions ADD COLUMN outcome_source TEXT NOT NULL DEFAULT 'MANUAL_STUDY'")
                connection.execute("CREATE INDEX IF NOT EXISTS idx_decisions_created_at ON decisions(created_at)")
        except (OSError, sqlite3.Error) as exc:
            if self.fail_on_error:
                self._storage_error("inicialização", exc)
            self.database_path = None

    def save(self, record: DecisionRecord) -> None:
        if not self.database_path:
            return
        placeholders = ", ".join("?" for _ in self._COLUMNS)
        columns = ", ".join(self._COLUMNS)
        values = tuple(record.to_dict()[column] for column in self._COLUMNS)
        try:
            with self._lock, self._connect() as connection:
                connection.execute(f"INSERT OR REPLACE INTO decisions ({columns}) VALUES ({placeholders})", values)
        except sqlite3.Error as exc:
            self._storage_error("gravação", exc)

    def load(self) -> list[DecisionRecord]:
        if not self.database_path:
            return []
        columns = ", ".join(self._COLUMNS)
        try:
            with self._lock, self._connect() as connection:
                rows = connection.execute(f"SELECT {columns} FROM decisions ORDER BY created_at ASC").fetchall()
            return [DecisionRecord(
                decision_id=row[0], created_at=row[1], symbol=row[2], timeframe=row[3],
                signal=row[4], score=float(row[5]), confirmed=bool(row[6]), reason=row[7],
                execution_allowed=bool(row[8]), outcome=row[9], outcome_source=row[10] if len(row) > 10 else "MANUAL_STUDY",
            ) for row in rows]
        except (sqlite3.Error, ValueError, TypeError) as exc:
            self._storage_error("leitura", exc)
            return []
