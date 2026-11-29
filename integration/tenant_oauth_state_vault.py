"""One-time, tenant-bound OAuth state for broker authorization callbacks.

Raw state is revealed once. Only its SHA-256 digest and trusted scope are
persisted. Storage adapters must make consume atomic to prevent replay.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


@runtime_checkable
class TenantOAuthStateStorage(Protocol):
    """Atomic persistence contract for short-lived OAuth state records."""

    production_durable: bool

    def issue_state(
        self, state_hash: str, owner: TenantContext, connection_id: str,
        provider_id: str, expires_at: str, now: str,
    ) -> None: ...

    def consume_state(
        self, state_hash: str, now: str,
    ) -> tuple[str, str, str] | None: ...


class SQLiteTenantOAuthStateStorage:
    """Single-instance SQLite adapter; not a multi-replica production store."""

    production_durable = False

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS tenant_oauth_states (
                    state_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL, connection_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL, expires_at TEXT NOT NULL,
                    consumed_at TEXT
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS idx_tenant_oauth_state_scope
                ON tenant_oauth_states(tenant_id, subject_id, connection_id)
            """)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10, isolation_level=None)

    def issue_state(
        self, state_hash: str, owner: TenantContext, connection_id: str,
        provider_id: str, expires_at: str, now: str,
    ) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM tenant_oauth_states WHERE expires_at < ? OR consumed_at IS NOT NULL",
                (now,),
            )
            db.execute("""
                INSERT INTO tenant_oauth_states
                (state_hash,tenant_id,subject_id,connection_id,provider_id,expires_at)
                VALUES(?,?,?,?,?,?)
            """, (
                state_hash, owner.tenant_id, owner.subject_id,
                connection_id, provider_id, expires_at,
            ))
            db.execute("COMMIT")

    def consume_state(self, state_hash: str, now: str) -> tuple[str, str, str] | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT tenant_id,subject_id,connection_id,provider_id,expires_at,consumed_at
                FROM tenant_oauth_states WHERE state_hash=?
            """, (state_hash,)).fetchone()
            if row is None or row[5] is not None:
                db.execute("ROLLBACK")
                return None
            try:
                expires = datetime.fromisoformat(row[4])
            except (TypeError, ValueError):
                db.execute("DELETE FROM tenant_oauth_states WHERE state_hash=?", (state_hash,))
                db.execute("COMMIT")
                return None
            current = datetime.fromisoformat(now)
            if expires.tzinfo is None or expires <= current:
                db.execute("DELETE FROM tenant_oauth_states WHERE state_hash=?", (state_hash,))
                db.execute("COMMIT")
                return None
            updated = db.execute(
                "UPDATE tenant_oauth_states SET consumed_at=? "
                "WHERE state_hash=? AND consumed_at IS NULL",
                (now, state_hash),
            )
            if updated.rowcount != 1:
                db.execute("ROLLBACK")
                return None
            db.execute("COMMIT")
        return row[0], row[1], row[2], row[3]


class TenantOAuthStateVault:
    """CSRF/replay protection for provider OAuth redirects."""

    def __init__(
        self, path: str | Path | None, connections: Any, *,
        allowed_providers: tuple[str, ...] = ("ctrader_open_api",),
        ttl_seconds: int = 600, storage: TenantOAuthStateStorage | None = None,
    ) -> None:
        if connections is None or not callable(getattr(connections, "list_connections", None)):
            raise ValueError("tenant provider connection registry is required")
        if not isinstance(allowed_providers, tuple) or not allowed_providers:
            raise ValueError("allowed_providers must be a non-empty tuple")
        if any(not isinstance(item, str) or not item for item in allowed_providers):
            raise ValueError("allowed provider identifiers are invalid")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 60 <= ttl_seconds <= 1800:
            raise ValueError("OAuth state TTL must be between 60 and 1800 seconds")
        if storage is None:
            if path is None:
                raise ValueError("SQLite path is required when no OAuth state adapter is injected")
            storage = SQLiteTenantOAuthStateStorage(path)
        if not isinstance(storage, TenantOAuthStateStorage):
            raise TypeError("OAuth state storage must implement atomic issue_state and consume_state")
        self.storage = storage
        self.connections = connections
        self.allowed_providers = frozenset(allowed_providers)
        self.ttl_seconds = ttl_seconds

    def _connect(self):
        """Compatibility/testing hook for the default SQLite adapter only."""
        connector = getattr(self.storage, "_connect", None)
        if not callable(connector):
            raise RuntimeError("the injected OAuth state adapter does not expose SQLite connections")
        return connector()

    @staticmethod
    def _digest(state: str) -> str:
        if not isinstance(state, str) or not 40 <= len(state) <= 256:
            raise ValueError("OAuth state inválido")
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    def issue(self, context: TenantContext, *, connection_id: str,
              provider_id: str) -> dict[str, Any]:
        owner = require_tenant_context(context)
        if provider_id not in self.allowed_providers:
            raise ValueError("OAuth provider não habilitado")
        account = next((item for item in self.connections.list_connections(owner)
                        if item["connection_id"] == connection_id), None)
        if account is None or account["provider_id"] != provider_id or account["status"] != "PENDING":
            raise PermissionError("conexão OAuth pendente não pertence a esta identidade")
        state = secrets.token_urlsafe(48)
        digest = self._digest(state)
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self.ttl_seconds)
        self.storage.issue_state(
            digest, owner, connection_id, provider_id, expires.isoformat(), now.isoformat()
        )
        return {"state": state, "expires_at": expires.isoformat(), "state_reveal": "ONE_TIME"}

    def consume(self, state: str) -> tuple[TenantContext, str, str] | None:
        try:
            digest = self._digest(state)
        except ValueError:
            return None
        consumed = self.storage.consume_state(digest, datetime.now(timezone.utc).isoformat())
        if consumed is None:
            return None
        tenant_id, subject_id, connection_id, provider_id = consumed
        return TenantContext(tenant_id, subject_id), connection_id, provider_id
