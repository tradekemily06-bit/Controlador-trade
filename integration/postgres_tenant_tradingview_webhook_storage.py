"""Shared PostgreSQL storage for hashed TradingView webhook secrets.

The adapter accepts only SHA-256 digests. Raw webhook secrets are generated
and revealed once by the vault and never persisted or returned by this layer.
"""
from __future__ import annotations

import hmac
import re
from typing import Any, Callable

from integration.tenant_tradingview_webhook_vault import TenantTradingViewWebhookStorage
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class PostgresTenantTradingViewWebhookStorage(TenantTradingViewWebhookStorage):
    """PostgreSQL adapter for tenant-scoped TradingView webhook secret hashes."""

    production_durable = True
    _HASH = re.compile(r"^[a-f0-9]{64}$")

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self._connection_factory = connection_factory
        self._schema_connection_factory = schema_connection_factory or connection_factory
        self._schema_initialized = False

    def initialize_schema(self) -> None:
        PostgresTenantStorage(
            self._connection_factory,
            schema_connection_factory=self._schema_connection_factory,
        ).initialize_schema()
        self._schema_initialized = True

    def _connection(self):
        if not self._schema_initialized:
            raise RuntimeError("PostgreSQL TradingView webhook schema has not been initialized")
        return self._connection_factory()

    @staticmethod
    def _owner(owner: TenantContext) -> tuple[str, str]:
        context = require_tenant_context(owner)
        return context.tenant_id, context.subject_id

    @classmethod
    def _digest(cls, secret_hash: str) -> str:
        if not isinstance(secret_hash, str) or not cls._HASH.fullmatch(secret_hash):
            raise ValueError("secret_hash must be a SHA-256 hex digest")
        return secret_hash

    def issue_secret(
        self, secret_hash: str, owner: TenantContext, connection_id: str
    ) -> None:
        digest = self._digest(secret_hash)
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            lock_key = "\x1f".join((tenant_id, subject_id, connection_id))
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (lock_key,),
            )
            cursor.execute("""
                UPDATE controlador_tenant_tradingview_webhook_secrets
                SET revoked=TRUE
                WHERE tenant_id=%s AND subject_id=%s
                  AND connection_id=%s AND revoked=FALSE
            """, (tenant_id, subject_id, connection_id))
            cursor.execute("""
                INSERT INTO controlador_tenant_tradingview_webhook_secrets
                    (secret_hash, tenant_id, subject_id, connection_id, revoked)
                VALUES (%s, %s, %s, %s, FALSE)
            """, (digest, tenant_id, subject_id, connection_id))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def resolve_secret(self, secret_hash: str):
        digest = self._digest(secret_hash)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT tenant_id, subject_id, connection_id
                FROM controlador_tenant_tradingview_webhook_secrets
                WHERE secret_hash=%s AND revoked=FALSE
            """, (digest,))
            row = cursor.fetchone()
            return None if row is None else (str(row[0]), str(row[1]), str(row[2]))
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def verify_secret(
        self, owner: TenantContext, connection_id: str, secret_hash: str
    ) -> bool:
        digest = self._digest(secret_hash)
        tenant_id, subject_id = self._owner(owner)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT secret_hash
                FROM controlador_tenant_tradingview_webhook_secrets
                WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                  AND revoked=FALSE
            """, (tenant_id, subject_id, connection_id))
            row = cursor.fetchone()
            return bool(row and hmac.compare_digest(str(row[0]), digest))
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def revoke_secret(self, owner: TenantContext, connection_id: str) -> bool:
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                UPDATE controlador_tenant_tradingview_webhook_secrets
                SET revoked=TRUE
                WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                  AND revoked=FALSE
            """, (tenant_id, subject_id, connection_id))
            changed = cursor.rowcount > 0
            connection.commit()
            return changed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
