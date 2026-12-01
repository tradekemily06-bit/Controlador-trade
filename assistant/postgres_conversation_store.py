from __future__ import annotations

import hashlib
import uuid
from typing import Any, Callable

from security.postgres_tenant_storage import PostgresTenantStorage


class PostgresAssistantConversationStore:
    """Shared PostgreSQL conversation store with hashed owner isolation."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory is required")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self.connection_factory = connection_factory
        self._ready = False

    def initialize_schema(self) -> None:
        PostgresTenantStorage(self.connection_factory).initialize_schema()
        self._ready = True

    def _connect(self):
        if not self._ready:
            raise RuntimeError("PostgreSQL assistant conversation schema has not been initialized")
        return self.connection_factory()

    @staticmethod
    def _owner(identity: Any) -> str:
        if not isinstance(identity, str):
            raise ValueError("identidade inválida")
        value = identity.strip()
        if not value:
            raise ValueError("identidade inválida")
        # TenantContext.key is already canonical and case-preserving; SQL
        # derives its hash from the signed tenant+subject claims. Legacy
        # single-user identities retain their historical case-fold behavior.
        if not (value.startswith("tenant:") and ":subject:" in value):
            value = value.casefold()
        return hashlib.sha256(value.encode()).hexdigest()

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

    def list(self, identity: str) -> list[dict[str, Any]]:
        owner = self._owner(identity)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT id AS conversation_id, title, updated_at
                FROM controlador_assistant_conversations
                WHERE owner=%s ORDER BY updated_at DESC LIMIT 30
                """,
                (owner,),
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

    def history(self, identity: str, cid: str, limit: int = 30) -> list[dict[str, Any]]:
        owner = self._owner(identity)
        conversation_id = self._conversation_id(cid)
        history_limit = self._history_limit(limit)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT 1 FROM controlador_assistant_conversations
                WHERE id=%s AND owner=%s
                """,
                (conversation_id, owner),
            )
            if cursor.fetchone() is None:
                raise PermissionError("conversa não encontrada")
            cursor.execute(
                """
                SELECT role, content, created_at
                FROM controlador_assistant_messages
                WHERE conversation_id=%s ORDER BY id DESC LIMIT %s
                """,
                (conversation_id, history_limit),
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

    def append(self, identity: str, cid: str | None, role: str, content: str) -> str:
        owner = self._owner(identity)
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
                    WHERE id=%s AND owner=%s FOR UPDATE
                    """,
                    (conversation_id, owner),
                )
                if cursor.fetchone() is None:
                    raise PermissionError("conversa não encontrada")
            else:
                conversation_id = str(uuid.uuid4())
                title = message_content.replace("\n", " ")[:72] or "Nova conversa"
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_conversations(id, owner, title)
                    VALUES (%s, %s, %s)
                    """,
                    (conversation_id, owner, title),
                )
            cursor.execute(
                """
                INSERT INTO controlador_assistant_messages(conversation_id, role, content)
                VALUES (%s, %s, %s)
                """,
                (conversation_id, message_role, message_content),
            )
            cursor.execute(
                """
                UPDATE controlador_assistant_conversations
                SET updated_at=CURRENT_TIMESTAMP WHERE id=%s
                """,
                (conversation_id,),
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

    def delete(self, identity: str, cid: str) -> bool:
        owner = self._owner(identity)
        conversation_id = self._conversation_id(cid)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT 1 FROM controlador_assistant_conversations
                WHERE id=%s AND owner=%s FOR UPDATE
                """,
                (conversation_id, owner),
            )
            if cursor.fetchone() is None:
                raise PermissionError("conversa não encontrada")
            cursor.execute(
                "DELETE FROM controlador_assistant_messages WHERE conversation_id=%s",
                (conversation_id,),
            )
            cursor.execute(
                "DELETE FROM controlador_assistant_conversations WHERE id=%s AND owner=%s",
                (conversation_id, owner),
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
