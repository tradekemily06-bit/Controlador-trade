"""Shared PostgreSQL persistence for encrypted tenant OAuth token envelopes.

The adapter stores only ciphertext produced by the vault's injected cipher.
It never receives plaintext access or refresh tokens and never implements
cryptography. SQLite remains the runtime default until explicit injection.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from integration.tenant_oauth_token_vault import TenantOAuthTokenStorage
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class PostgresTenantOAuthTokenStorage(TenantOAuthTokenStorage):
    """PostgreSQL adapter for the encrypted OAuth token storage contract."""

    production_durable = True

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
        # Applies the canonical checksum-tracked migration chain, including v4.
        PostgresTenantStorage(
            self._connection_factory,
            schema_connection_factory=self._schema_connection_factory,
        ).initialize_schema()
        self._schema_initialized = True

    def _connection(self):
        if not self._schema_initialized:
            raise RuntimeError("PostgreSQL OAuth token schema has not been initialized")
        return self._connection_factory()

    @staticmethod
    def _limit(limit: int, *, maximum: int = 1001) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
            raise ValueError(f"limit must be an integer between 1 and {maximum}")
        return limit

    @staticmethod
    def _iso(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, str):
            return value
        raise RuntimeError("PostgreSQL returned an unsupported timestamp value")

    @staticmethod
    def _owner(owner: TenantContext) -> tuple[str, str]:
        context = require_tenant_context(owner)
        return context.tenant_id, context.subject_id

    def store_token(
        self, owner: TenantContext, connection_id: str, provider_id: str,
        key_id: str, ciphertext_b64: str, expires_at: str | None,
        scopes_json: str, updated_at: str,
    ) -> None:
        tenant_id, subject_id = self._owner(owner)
        if not all(isinstance(value, str) and value for value in (
            connection_id, provider_id, key_id, ciphertext_b64, scopes_json, updated_at
        )):
            raise ValueError("OAuth token envelope metadata is incomplete")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                INSERT INTO controlador_tenant_oauth_tokens
                    (tenant_id, subject_id, connection_id, provider_id, key_id,
                     ciphertext_b64, expires_at, scopes_json, updated_at, revoked_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s::timestamptz,
                        %s, %s::timestamptz, NULL)
                ON CONFLICT (tenant_id, subject_id, connection_id) DO UPDATE SET
                    provider_id=EXCLUDED.provider_id,
                    key_id=EXCLUDED.key_id,
                    ciphertext_b64=EXCLUDED.ciphertext_b64,
                    expires_at=EXCLUDED.expires_at,
                    scopes_json=EXCLUDED.scopes_json,
                    updated_at=EXCLUDED.updated_at,
                    revoked_at=NULL
            """, (
                tenant_id, subject_id, connection_id, provider_id, key_id,
                ciphertext_b64, expires_at, scopes_json, updated_at,
            ))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def get_token(self, owner: TenantContext, connection_id: str):
        tenant_id, subject_id = self._owner(owner)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT provider_id, key_id, ciphertext_b64, expires_at,
                       scopes_json, revoked_at
                FROM controlador_tenant_oauth_tokens
                WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
            """, (tenant_id, subject_id, connection_id))
            row = cursor.fetchone()
            if row is None:
                return None
            return (
                row[0], row[1], row[2], self._iso(row[3]), row[4],
                self._iso(row[5]),
            )
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def list_refresh_owners(self, limit: int) -> list[tuple[str, str]]:
        self._limit(limit)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT DISTINCT tenant_id, subject_id
                FROM controlador_tenant_oauth_tokens
                WHERE provider_id='ctrader_open_api' AND revoked_at IS NULL
                ORDER BY tenant_id, subject_id
                LIMIT %s
            """, (limit,))
            return [(str(row[0]), str(row[1])) for row in cursor.fetchall()]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def list_owner_connection_ids(self, owner: TenantContext) -> list[str]:
        tenant_id, subject_id = self._owner(owner)
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT connection_id
                FROM controlador_tenant_oauth_tokens
                WHERE tenant_id=%s AND subject_id=%s
                  AND provider_id='ctrader_open_api' AND revoked_at IS NULL
                ORDER BY connection_id
            """, (tenant_id, subject_id))
            return [str(row[0]) for row in cursor.fetchall()]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def refresh_candidates(self, owner: TenantContext, cutoff: str, limit: int):
        tenant_id, subject_id = self._owner(owner)
        self._limit(limit, maximum=1000)
        if not isinstance(cutoff, str) or not cutoff:
            raise ValueError("cutoff must be an ISO timestamp")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT connection_id, provider_id, expires_at
                FROM controlador_tenant_oauth_tokens
                WHERE tenant_id=%s AND subject_id=%s AND revoked_at IS NULL
                  AND expires_at IS NOT NULL AND expires_at<=%s::timestamptz
                ORDER BY expires_at, connection_id
                LIMIT %s
            """, (tenant_id, subject_id, cutoff, limit))
            return [
                (str(row[0]), str(row[1]), self._iso(row[2]))
                for row in cursor.fetchall()
            ]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def revoke_token(
        self, owner: TenantContext, connection_id: str, now: str
    ) -> bool:
        tenant_id, subject_id = self._owner(owner)
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("connection_id is required")
        if not isinstance(now, str) or not now:
            raise ValueError("now must be an ISO timestamp")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                UPDATE controlador_tenant_oauth_tokens
                SET revoked_at=%s::timestamptz, ciphertext_b64='', updated_at=%s::timestamptz
                WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                  AND revoked_at IS NULL
            """, (now, now, tenant_id, subject_id, connection_id))
            changed = cursor.rowcount == 1
            connection.commit()
            return changed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
