"""Shared PostgreSQL storage for hashed MT5 DEMO relay credentials.

Only SHA-256 digests are stored. Raw relay tokens are generated and revealed
once by the vault and are never passed to this adapter.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from integration.tenant_mt5_relay_onboarding import TenantMT5RelayTokenStorage
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class PostgresTenantMT5RelayTokenStorage(TenantMT5RelayTokenStorage):
    """PostgreSQL adapter with atomic replacement and tenant-scoped lookups."""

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
            raise RuntimeError("PostgreSQL MT5 relay token schema has not been initialized")
        return self._connection_factory()

    @staticmethod
    def _owner(owner: TenantContext) -> tuple[str, str]:
        context = require_tenant_context(owner)
        return context.tenant_id, context.subject_id

    @classmethod
    def _digest(cls, token_hash: str) -> str:
        if not isinstance(token_hash, str) or not cls._HASH.fullmatch(token_hash):
            raise ValueError("token_hash must be a SHA-256 hex digest")
        return token_hash

    def issue_token(
        self, token_hash: str, owner: TenantContext,
        connection_id: str, source_id: str,
    ) -> None:
        digest = self._digest(token_hash)
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        if (not isinstance(source_id, str) or not source_id.startswith("mt5_")
                or not 8 <= len(source_id) <= 64):
            raise ValueError("source_id is invalid")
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
                UPDATE controlador_tenant_mt5_relay_tokens
                SET revoked=TRUE
                WHERE tenant_id=%s AND subject_id=%s
                  AND connection_id=%s AND revoked=FALSE
            """, (tenant_id, subject_id, connection_id))
            cursor.execute("""
                INSERT INTO controlador_tenant_mt5_relay_tokens
                    (token_hash, tenant_id, subject_id, connection_id, source_id, revoked)
                VALUES (%s, %s, %s, %s, %s, FALSE)
            """, (digest, tenant_id, subject_id, connection_id, source_id))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def resolve_token(self, token_hash: str):
        digest = self._digest(token_hash)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT tenant_id, subject_id, connection_id
                FROM controlador_tenant_mt5_relay_tokens
                WHERE token_hash=%s AND revoked=FALSE
            """, (digest,))
            row = cursor.fetchone()
            return None if row is None else (str(row[0]), str(row[1]), str(row[2]))
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def source_id(self, owner: TenantContext, connection_id: str) -> str | None:
        tenant_id, subject_id = self._owner(owner)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT source_id
                FROM controlador_tenant_mt5_relay_tokens
                WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                  AND revoked=FALSE
                ORDER BY created_at DESC
                LIMIT 1
            """, (tenant_id, subject_id, connection_id))
            row = cursor.fetchone()
            return None if row is None else str(row[0])
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def revoke_token(self, owner: TenantContext, connection_id: str) -> bool:
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                UPDATE controlador_tenant_mt5_relay_tokens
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
