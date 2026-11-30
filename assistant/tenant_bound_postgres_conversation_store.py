from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from assistant.postgres_conversation_store import PostgresAssistantConversationStore
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class TenantBoundPostgresAssistantConversationStore(PostgresAssistantConversationStore):
    """Bind the existing PostgreSQL conversation API to one trusted tenant pair.

    The persisted owner digest is derived from both tenant_id and subject_id,
    so identical subject strings in different tenants do not share
    conversations. Legacy history can be imported with the explicit
    LegacyAssistantConversationMigrator runbook.
    """

    def __init__(
        self, connection_factory: Callable[[], Any], context: TenantContext
    ) -> None:
        super().__init__(connection_factory)
        self.context = require_tenant_context(context)

    @staticmethod
    def _owner(identity: Any) -> str:
        if type(identity) is not TenantContext:
            raise PermissionError("trusted tenant context is required")
        trusted = require_tenant_context(identity)
        encoded = json.dumps(
            [trusted.tenant_id, trusted.subject_id],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _bound_context(self, identity: Any) -> TenantContext:
        if isinstance(identity, TenantContext):
            supplied = require_tenant_context(identity)
            if supplied != self.context:
                raise PermissionError("conversation identity does not match trusted tenant context")
            return self.context
        if not isinstance(identity, str) or identity != self.context.subject_id:
            raise PermissionError("conversation identity does not match trusted tenant context")
        return self.context

    def list(self, identity: str | TenantContext) -> list[dict[str, Any]]:
        return super().list(self._bound_context(identity))

    def history(self, identity: str | TenantContext, cid: str, limit: int = 30) -> list[dict[str, Any]]:
        return super().history(self._bound_context(identity), cid, limit)

    def append(
        self, identity: str | TenantContext, cid: str | None, role: str, content: str,
        *, idempotency_key: str | None = None,
    ) -> str:
        return super().append(
            self._bound_context(identity), cid, role, content,
            idempotency_key=idempotency_key,
        )

    def get_by_idempotency_key(
        self, identity: str | TenantContext, idempotency_key: str
    ) -> dict[str, Any] | None:
        return super().get_by_idempotency_key(
            self._bound_context(identity), idempotency_key
        )

    def delete(self, identity: str | TenantContext, cid: str) -> bool:
        return super().delete(self._bound_context(identity), cid)

    def readiness(self) -> dict[str, object]:
        return {
            "status": "TENANT_BOUND_POSTGRES_CONVERSATIONS",
            "tenant_scoped": True,
            "tenant_context_required": True,
            "legacy_history_migrated": False,
            "production_durable": True,
            "schema_initialized": self._ready,
        }
