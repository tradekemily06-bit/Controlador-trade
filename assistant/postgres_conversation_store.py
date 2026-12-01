from __future__ import annotations

import hashlib
import uuid
from typing import Any, Callable

from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


class PostgresAssistantConversationStore:
    """Shared PostgreSQL conversation store scoped by verified tenant + subject."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self.connection_factory = connection_factory
        self.schema_connection_factory = schema_connection_factory or connection_factory
        self._ready = False

    @property
    def production_durable(self) -> bool:
        # Re-read the signed attestation on each operation; expiry must revoke
        # remote conversation access without requiring a process restart.
        return getattr(self.connection_factory, "production_durable", False) is True

    @property
    def ready_for_production(self) -> bool:
        return self._ready and self.production_durable

    def initialize_schema(self) -> None:
        # Runtime identities verify an already-migrated schema only. DDL belongs
        # to the separately controlled migration identity, never this app role.
        PostgresTenantStorage(
            self.connection_factory,
            schema_connection_factory=self.schema_connection_factory,
        ).verify_schema(
            connection_factory=self.schema_connection_factory,
            expected_role="controlador_app",
        )
        self._ready = True

    def _connect(self):
        if not self._ready:
            raise RuntimeError("PostgreSQL assistant conversation schema has not been initialized")
        if not self.ready_for_production:
            raise RuntimeError("durable PostgreSQL backup/restore attestation is required for remote assistant history")
        return self.connection_factory()

    @staticmethod
    def _scope(context: TenantContext) -> tuple[str, str, str]:
        if not isinstance(context, TenantContext):
            raise TypeError("TenantContext verificado é obrigatório")
        tenant_id, subject_id = context.tenant_id, context.subject_id
        canonical = f"{len(tenant_id)}:{tenant_id}{len(subject_id)}:{subject_id}"
        owner_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return tenant_id, subject_id, owner_hash

    @staticmethod
    def _conversation_id(value: Any, *, optional: bool = False) -> str | None:
        if optional and value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("identificador de conversa inválido")
        normalized = value.strip()
        if optional and not normalized:
            return None
        if not normalized or len(normalized) > 80:
            raise ValueError("identificador de conversa inválido")
        return normalized

    @staticmethod
    def _history_limit(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 50:
            raise ValueError("limite de histórico inválido")
        return value

    @staticmethod
    def _message(role: Any, content: Any) -> tuple[str, str]:
        if not isinstance(role, str) or role not in ("user", "assistant"):
            raise ValueError("mensagem inválida")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("mensagem inválida")
        return role, content.strip()

    def list(self, context: TenantContext) -> list[dict[str, Any]]:
        tenant_id, subject_id, _ = self._scope(context)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT id AS conversation_id, title, updated_at
                FROM controlador_assistant_conversations
                WHERE tenant_id=%s AND subject_id=%s
                ORDER BY updated_at DESC LIMIT 30
                """,
                (tenant_id, subject_id),
            )
            rows = cursor.fetchall()
            return [
                {"conversation_id": str(row[0]), "title": str(row[1]), "updated_at": row[2].isoformat()}
                for row in rows
            ]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def history(self, context: TenantContext, cid: str, limit: int = 30) -> list[dict[str, Any]]:
        tenant_id, subject_id, _ = self._scope(context)
        conversation_id = self._conversation_id(cid)
        history_limit = self._history_limit(limit)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT 1 FROM controlador_assistant_conversations
                WHERE id=%s AND tenant_id=%s AND subject_id=%s
                """,
                (conversation_id, tenant_id, subject_id),
            )
            if cursor.fetchone() is None:
                raise PermissionError("conversa não encontrada")
            cursor.execute(
                """
                SELECT role, content, created_at
                FROM controlador_assistant_messages
                WHERE conversation_id=%s AND tenant_id=%s AND subject_id=%s
                ORDER BY id DESC LIMIT %s
                """,
                (conversation_id, tenant_id, subject_id, history_limit),
            )
            rows = cursor.fetchall()
            return [
                {"role": row[0], "content": row[1], "created_at": row[2].isoformat()}
                for row in reversed(rows)
            ]
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def append(
        self, context: TenantContext, cid: str | None, role: str, content: str
    ) -> str:
        tenant_id, subject_id, owner_hash = self._scope(context)
        message_role, message_content = self._message(role, content)
        conversation_id = self._conversation_id(cid, optional=True)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            if conversation_id:
                cursor.execute(
                    """
                    SELECT 1 FROM controlador_assistant_conversations
                    WHERE id=%s AND tenant_id=%s AND subject_id=%s FOR UPDATE
                    """,
                    (conversation_id, tenant_id, subject_id),
                )
                if cursor.fetchone() is None:
                    raise PermissionError("conversa não encontrada")
            else:
                conversation_id = str(uuid.uuid4())
                title = message_content.replace("\n", " ")[:72] or "Nova conversa"
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_conversations
                        (id,owner,title,tenant_id,subject_id)
                    VALUES (%s,%s,%s,%s,%s)
                    """,
                    (conversation_id, owner_hash, title, tenant_id, subject_id),
                )
            cursor.execute(
                """
                INSERT INTO controlador_assistant_messages
                    (conversation_id,role,content,tenant_id,subject_id)
                VALUES (%s,%s,%s,%s,%s)
                """,
                (conversation_id, message_role, message_content, tenant_id, subject_id),
            )
            cursor.execute(
                """
                UPDATE controlador_assistant_conversations
                SET updated_at=CURRENT_TIMESTAMP
                WHERE id=%s AND tenant_id=%s AND subject_id=%s
                """,
                (conversation_id, tenant_id, subject_id),
            )
            connection.commit()
            return conversation_id
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def delete(self, context: TenantContext, cid: str) -> bool:
        tenant_id, subject_id, _ = self._scope(context)
        conversation_id = self._conversation_id(cid)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT 1 FROM controlador_assistant_conversations
                WHERE id=%s AND tenant_id=%s AND subject_id=%s FOR UPDATE
                """,
                (conversation_id, tenant_id, subject_id),
            )
            if cursor.fetchone() is None:
                raise PermissionError("conversa não encontrada")
            cursor.execute(
                """
                DELETE FROM controlador_assistant_messages
                WHERE conversation_id=%s AND tenant_id=%s AND subject_id=%s
                """,
                (conversation_id, tenant_id, subject_id),
            )
            cursor.execute(
                """
                DELETE FROM controlador_assistant_conversations
                WHERE id=%s AND tenant_id=%s AND subject_id=%s
                """,
                (conversation_id, tenant_id, subject_id),
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
