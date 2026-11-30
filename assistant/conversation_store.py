from __future__ import annotations

import hashlib
import json

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path


class AssistantConversationStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS conversations("
                "id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, "
                "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS messages("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, "
                "role TEXT NOT NULL CHECK(role IN ('user','assistant')), "
                "content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "idempotency_key TEXT)"
            )
            columns = {str(row[1]) for row in db.execute("PRAGMA table_info(messages)").fetchall()}
            if "idempotency_key" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN idempotency_key TEXT")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS messages_idempotency_key "
                "ON messages(idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS conversations_owner "
                "ON conversations(owner,updated_at DESC)"
            )

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 10000")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _owner(identity):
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
    def _conversation_id(value, *, optional=False):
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
    def _history_limit(value):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 50:
            raise ValueError("limite de histórico inválido")
        return value

    @staticmethod
    def _message(role, content):
        if not isinstance(role, str) or role not in ("user", "assistant"):
            raise ValueError("mensagem inválida")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("mensagem inválida")
        return role, content.strip()

    @classmethod
    def _idempotency_key(cls, identity, value):
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise ValueError("chave de idempotência inválida")
        owner = cls._owner(identity)
        return hashlib.sha256(
            f"{owner}\x1f{value.strip()}".encode("utf-8")
        ).hexdigest()

    def list(self, identity):
        owner = self._owner(identity)
        with self._db() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id AS conversation_id,title,updated_at "
                    "FROM conversations WHERE owner=? ORDER BY updated_at DESC LIMIT 30",
                    (owner,),
                )
            ]

    def history(self, identity, cid, limit=30):
        owner = self._owner(identity)
        conversation_id = self._conversation_id(cid)
        history_limit = self._history_limit(limit)
        with self._db() as db:
            exists = db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone()
            if not exists:
                raise PermissionError("conversa não encontrada")
            rows = db.execute(
                "SELECT role,content,created_at FROM messages "
                "WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
                (conversation_id, history_limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def append(self, identity, cid, role, content, *, idempotency_key=None):
        owner = self._owner(identity)
        message_role, message_content = self._message(role, content)
        conversation_id = self._conversation_id(cid, optional=True)
        storage_key = self._idempotency_key(identity, idempotency_key)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if storage_key is not None:
                existing = db.execute(
                    """SELECT m.conversation_id,m.role,m.content
                    FROM messages m JOIN conversations c ON c.id=m.conversation_id
                    WHERE c.owner=? AND m.idempotency_key=?""",
                    (owner, storage_key),
                ).fetchone()
                if existing is not None:
                    existing_cid = str(existing["conversation_id"])
                    if (
                        existing["role"] != message_role
                        or existing["content"] != message_content
                        or (conversation_id is not None and conversation_id != existing_cid)
                    ):
                        raise ValueError("chave de idempotência reutilizada com conteúdo diferente")
                    return existing_cid
            if conversation_id:
                exists = db.execute(
                    "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                    (conversation_id, owner),
                ).fetchone()
                if not exists:
                    raise PermissionError("conversa não encontrada")
            else:
                conversation_id = str(uuid.uuid4())
                title = message_content.replace("\\n", " ")[:72] or "Nova conversa"
                db.execute(
                    "INSERT INTO conversations(id,owner,title) VALUES(?,?,?)",
                    (conversation_id, owner, title),
                )
            db.execute(
                "INSERT INTO messages(conversation_id,role,content,idempotency_key) VALUES(?,?,?,?)",
                (conversation_id, message_role, message_content, storage_key),
            )
            db.execute(
                "UPDATE conversations SET updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (conversation_id,),
            )
        return conversation_id

    def get_by_idempotency_key(self, identity, idempotency_key):
        owner = self._owner(identity)
        storage_key = self._idempotency_key(identity, idempotency_key)
        if storage_key is None:
            return None
        with self._db() as db:
            row = db.execute(
                """SELECT m.conversation_id,m.role,m.content,m.created_at
                FROM messages m JOIN conversations c ON c.id=m.conversation_id
                WHERE c.owner=? AND m.idempotency_key=?""",
                (owner, storage_key),
            ).fetchone()
        return None if row is None else dict(row)

    def delete(self, identity, cid):
        owner = self._owner(identity)
        conversation_id = self._conversation_id(cid)
        with self._db() as db:
            exists = db.execute(
                "SELECT 1 FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            ).fetchone()
            if not exists:
                raise PermissionError("conversa não encontrada")
            db.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
            db.execute(
                "DELETE FROM conversations WHERE id=? AND owner=?",
                (conversation_id, owner),
            )
        return True
