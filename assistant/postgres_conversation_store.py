from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Callable

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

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
        if isinstance(identity, TenantContext):
            trusted = require_tenant_context(identity)
            value = json.dumps(
                [trusted.tenant_id, trusted.subject_id],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            return hashlib.sha256(value.encode("utf-8")).hexdigest()
        if not isinstance(identity, str):
            raise ValueError("identidade inválida")
        value = identity.strip().casefold()
        if not value:
            raise ValueError("identidade inválida")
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

    @classmethod
    def _idempotency_key(cls, identity: Any, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise ValueError("chave de idempotência inválida")
        owner = cls._owner(identity)
        return hashlib.sha256(
            f"{owner}\x1f{value.strip()}".encode("utf-8")
        ).hexdigest()

    def list(self, identity: str | TenantContext) -> list[dict[str, Any]]:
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

    def history(self, identity: str | TenantContext, cid: str, limit: int = 30) -> list[dict[str, Any]]:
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

    def append(
        self, identity: str, cid: str | None, role: str, content: str,
        *, idempotency_key: str | None = None,
    ) -> str:
        owner = self._owner(identity)
        message_role, message_content = self._message(role, content)
        conversation_id = self._conversation_id(cid, optional=True)
        storage_key = self._idempotency_key(identity, idempotency_key)
        connection = self._connect()
        cursor = None
        created_conversation = False
        try:
            cursor = connection.cursor()
            if storage_key is not None:
                cursor.execute(
                    """
                    SELECT m.conversation_id, m.role, m.content
                    FROM controlador_assistant_messages m
                    JOIN controlador_assistant_conversations c ON c.id=m.conversation_id
                    WHERE c.owner=%s AND m.idempotency_key=%s
                    """,
                    (owner, storage_key),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    existing_cid = str(existing[0])
                    if (
                        existing[1] != message_role
                        or existing[2] != message_content
                        or (conversation_id is not None and conversation_id != existing_cid)
                    ):
                        raise ValueError("chave de idempotência reutilizada com conteúdo diferente")
                    connection.commit()
                    return existing_cid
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
                title = message_content.replace("\\n", " ")[:72] or "Nova conversa"
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_conversations(id, owner, title)
                    VALUES (%s, %s, %s)
                    """,
                    (conversation_id, owner, title),
                )
                created_conversation = True
            if storage_key is None:
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_messages(conversation_id, role, content)
                    VALUES (%s, %s, %s)
                    """,
                    (conversation_id, message_role, message_content),
                )
                inserted = True
            else:
                cursor.execute(
                    """
                    INSERT INTO controlador_assistant_messages(
                        conversation_id, role, content, idempotency_key
                    ) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                    """,
                    (conversation_id, message_role, message_content, storage_key),
                )
                inserted = cursor.rowcount == 1
            if not inserted:
                if created_conversation:
                    cursor.execute(
                        "DELETE FROM controlador_assistant_conversations WHERE id=%s",
                        (conversation_id,),
                    )
                cursor.execute(
                    """
                    SELECT m.conversation_id, m.role, m.content
                    FROM controlador_assistant_messages m
                    JOIN controlador_assistant_conversations c ON c.id=m.conversation_id
                    WHERE c.owner=%s AND m.idempotency_key=%s
                    """,
                    (owner, storage_key),
                )
                existing = cursor.fetchone()
                if existing is None or existing[1] != message_role or existing[2] != message_content:
                    raise ValueError("chave de idempotência reutilizada com conteúdo diferente")
                existing_cid = str(existing[0])
                if cid is not None and str(cid).strip() != existing_cid:
                    raise ValueError("chave de idempotência pertence a outra conversa")
                connection.commit()
                return existing_cid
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

    def get_by_idempotency_key(
        self, identity: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        owner = self._owner(identity)
        storage_key = self._idempotency_key(identity, idempotency_key)
        if storage_key is None:
            return None
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT m.conversation_id, m.role, m.content, m.created_at
                FROM controlador_assistant_messages m
                JOIN controlador_assistant_conversations c ON c.id=m.conversation_id
                WHERE c.owner=%s AND m.idempotency_key=%s
                """,
                (owner, storage_key),
            )
            row = cursor.fetchone()
            return None if row is None else {
                "conversation_id": str(row[0]),
                "role": str(row[1]),
                "content": str(row[2]),
                "created_at": row[3].isoformat(),
            }
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def delete(self, identity: str | TenantContext, cid: str) -> bool:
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
