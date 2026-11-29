"""One-time secret provisioning for tenant-scoped TradingView alert webhooks."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


@runtime_checkable
class TenantTradingViewWebhookStorage(Protocol):
    """Atomic storage contract for tenant-owned webhook credentials."""
    production_durable: bool
    def issue_secret(self, secret_hash: str, owner: TenantContext, connection_id: str) -> None: ...
    def resolve_secret(self, secret_hash: str): ...
    def verify_secret(self, owner: TenantContext, connection_id: str, secret_hash: str) -> bool: ...
    def revoke_secret(self, owner: TenantContext, connection_id: str) -> bool: ...


class SQLiteTenantTradingViewWebhookStorage:
    """Local SQLite adapter; stores only hashes and remains single-instance."""
    production_durable = False

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS tenant_tradingview_webhook_secrets (
                    secret_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL, connection_id TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                )
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def issue_secret(self, secret_hash, owner, connection_id):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                UPDATE tenant_tradingview_webhook_secrets SET revoked=1
                WHERE tenant_id=? AND subject_id=? AND connection_id=? AND revoked=0
            """, (owner.tenant_id, owner.subject_id, connection_id))
            db.execute("""
                INSERT INTO tenant_tradingview_webhook_secrets
                (secret_hash,tenant_id,subject_id,connection_id)
                VALUES(?,?,?,?)
            """, (secret_hash, owner.tenant_id, owner.subject_id, connection_id))
            db.execute("COMMIT")

    def resolve_secret(self, secret_hash):
        with self._connect() as db:
            row = db.execute("""
                SELECT tenant_id,subject_id,connection_id
                FROM tenant_tradingview_webhook_secrets
                WHERE secret_hash=? AND revoked=0
            """, (secret_hash,)).fetchone()
        return None if row is None else (row["tenant_id"], row["subject_id"], row["connection_id"])

    def verify_secret(self, owner, connection_id, secret_hash):
        with self._connect() as db:
            row = db.execute("""
                SELECT secret_hash FROM tenant_tradingview_webhook_secrets
                WHERE tenant_id=? AND subject_id=? AND connection_id=? AND revoked=0
            """, (owner.tenant_id, owner.subject_id, connection_id)).fetchone()
        return bool(row and hmac.compare_digest(row["secret_hash"], secret_hash))

    def revoke_secret(self, owner, connection_id):
        with self._connect() as db:
            cursor = db.execute("""
                UPDATE tenant_tradingview_webhook_secrets SET revoked=1
                WHERE tenant_id=? AND subject_id=? AND connection_id=? AND revoked=0
            """, (owner.tenant_id, owner.subject_id, connection_id))
        return cursor.rowcount > 0


class TenantTradingViewWebhookVault:
    """Resolves webhook secrets to server-owned identity without storing plaintext."""

    def __init__(self, path: str | Path | None, connections: Any, *,
                 storage: TenantTradingViewWebhookStorage | None = None) -> None:
        if connections is None or not callable(getattr(connections, "list_connections", None)):
            raise ValueError("tenant provider connection registry is required")
        if storage is None:
            if path is None:
                raise ValueError("SQLite path is required when no TradingView adapter is injected")
            storage = SQLiteTenantTradingViewWebhookStorage(path)
        if not isinstance(storage, TenantTradingViewWebhookStorage):
            raise TypeError("TradingView webhook storage must implement the complete atomic secret contract")
        self.storage = storage
        self.connections = connections

    def _connect(self):
        connector = getattr(self.storage, "_connect", None)
        if not callable(connector):
            raise RuntimeError("the injected TradingView adapter does not expose SQLite connections")
        return connector()

    @staticmethod
    def _hash(secret: str) -> str:
        if not isinstance(secret, str) or not 40 <= len(secret) <= 256:
            raise ValueError("segredo TradingView inválido")
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()

    def issue(self, context: TenantContext, connection_id: str) -> str:
        owner = require_tenant_context(context)
        account = next((item for item in self.connections.list_connections(owner)
                        if item["connection_id"] == connection_id), None)
        if account is None or account["provider_id"] != "tradingview_webhook" or account["status"] != "PENDING":
            raise PermissionError("conexão TradingView pendente não encontrada")
        secret = secrets.token_urlsafe(48)
        self.storage.issue_secret(self._hash(secret), owner, connection_id)
        return secret

    def resolve_secret(self, secret: str):
        try:
            digest = self._hash(secret)
        except ValueError:
            return None
        resolved = self.storage.resolve_secret(digest)
        if resolved is None:
            return None
        tenant_id, subject_id, connection_id = resolved
        return TenantContext(tenant_id, subject_id), connection_id

    def verify(self, context: TenantContext, connection_id: str, secret: str) -> bool:
        owner = require_tenant_context(context)
        try:
            digest = self._hash(secret)
        except ValueError:
            return False
        return self.storage.verify_secret(owner, connection_id, digest)

    def revoke(self, context: TenantContext, connection_id: str) -> bool:
        owner = require_tenant_context(context)
        return self.storage.revoke_secret(owner, connection_id)


class TenantTradingViewWebhookOnboardingService:
    def __init__(self, connections: Any, vault: TenantTradingViewWebhookVault) -> None:
        self.connections = connections
        self.vault = vault

    def provision(self, context: TenantContext, *, account_alias: str) -> dict[str, Any]:
        owner = require_tenant_context(context)
        record = self.connections.record_pending_connection(
            owner, provider_id="tradingview_webhook", account_alias=account_alias,
            account_reference="webhook:" + secrets.token_hex(12),
            capabilities=["alerts:receive"],
        )
        try:
            secret = self.vault.issue(owner, record["connection_id"])
        except Exception:
            self.connections.mark_disconnected(owner, connection_id=record["connection_id"])
            raise
        return {
            **record, "webhook_secret": secret,
            "endpoint_path": f"/api/webhooks/tradingview/{record['connection_id']}",
            "secret_reveal": "ONE_TIME",
            "read_only": True, "execution_authorized": False,
        }
