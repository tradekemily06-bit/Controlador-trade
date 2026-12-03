"""Shared PostgreSQL persistence for one-time tenant OAuth state.

Only SHA-256 state digests are stored. Consumption is a single conditional
UPDATE ... RETURNING statement, so concurrent callbacks cannot both succeed.
"""
from __future__ import annotations

from typing import Any, Callable

from security.tenant_context import TenantContext
from security.postgres_tenant_storage import PostgresTenantStorage


class PostgresTenantOAuthStateStorage:
    """PostgreSQL adapter for TenantOAuthStateVault's atomic storage contract."""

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
        # Reuse the canonical, checksum-tracked migration chain (v1-v3).
        PostgresTenantStorage(
            self._connection_factory,
            schema_connection_factory=self._schema_connection_factory,
        ).initialize_schema()
        self._schema_initialized = True

    def _connection(self):
        if not self._schema_initialized:
            raise RuntimeError("PostgreSQL OAuth state schema has not been initialized")
        return self._connection_factory()

    def issue_state(
        self, state_hash: str, owner: TenantContext, connection_id: str,
        provider_id: str, expires_at: str, now: str,
    ) -> None:
        if not isinstance(state_hash, str) or len(state_hash) != 64:
            raise ValueError("state_hash must be a SHA-256 hex digest")
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                DELETE FROM controlador_tenant_oauth_states
                WHERE expires_at < %s::timestamptz OR consumed_at IS NOT NULL
            """, (now,))
            cursor.execute("""
                INSERT INTO controlador_tenant_oauth_states
                    (state_hash, tenant_id, subject_id, connection_id,
                     provider_id, expires_at, consumed_at)
                VALUES (%s, %s, %s, %s, %s, %s::timestamptz, NULL)
            """, (
                state_hash, owner.tenant_id, owner.subject_id,
                connection_id, provider_id, expires_at,
            ))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def consume_state(self, state_hash: str, now: str) -> tuple[str, str, str, str] | None:
        if not isinstance(state_hash, str) or len(state_hash) != 64:
            return None
        connection = self._connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                UPDATE controlador_tenant_oauth_states
                SET consumed_at = %s::timestamptz
                WHERE state_hash = %s
                  AND consumed_at IS NULL
                  AND expires_at > %s::timestamptz
                RETURNING tenant_id, subject_id, connection_id, provider_id
            """, (now, state_hash, now))
            row = cursor.fetchone()
            connection.commit()
            return None if row is None else (str(row[0]), str(row[1]), str(row[2]), str(row[3]))
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
