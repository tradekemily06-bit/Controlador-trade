from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


class TenantAssistantDataConsentStore:
    """Tenant/subject-scoped append-only event log for external AI data consent."""

    STORAGE_KEY = "assistant.external_data_consent.events.v1"
    POLICY_VERSION = "2026-12-15-v1"
    SCOPE = "fiscal_context_and_recent_conversation_to_openai"

    def __init__(self, storage: TenantAtomicListStorage) -> None:
        if (
            not callable(getattr(storage, "get", None))
            or not callable(getattr(storage, "append_unique_list_item", None))
        ):
            raise TypeError("assistant consent storage must implement tenant reads and atomic append")
        self.storage = storage

    @classmethod
    def policy(cls) -> dict[str, str]:
        return {
            "policy_version": cls.POLICY_VERSION,
            "scope": cls.SCOPE,
            "provider": "OpenAI API",
            "disclosure": (
                "Ao aceitar, você autoriza o envio à OpenAI API do contexto fiscal "
                "individual preparado pelo Controlador e das mensagens recentes desta "
                "conversa para gerar respostas. O envio é limitado ao seu tenant e "
                "usuário autenticados. Revogar bloqueia envios futuros; não desfaz "
                "processamentos já realizados pelo provedor nem apaga o histórico "
                "armazenado pelo Controlador. Solicitações já iniciadas não podem ser "
                "canceladas pela revogação. Consulte os termos e a política de privacidade "
                "do provedor antes de consentir."
            ),
        }

    def record(
        self,
        context: TenantContext,
        *,
        action: str,
        policy_version: str,
    ) -> dict[str, Any]:
        owner = require_tenant_context(context)
        normalized_action = action.strip().upper() if isinstance(action, str) else ""
        if normalized_action not in {"GRANTED", "REVOKED"}:
            raise ValueError("action must be GRANT or REVOKE")
        if policy_version != self.POLICY_VERSION:
            raise ValueError("policy_version is not current; refresh the consent disclosure")
        event = {
            "event_id": uuid4().hex,
            "action": normalized_action,
            "scope": self.SCOPE,
            "provider": "OpenAI API",
            "policy_version": self.POLICY_VERSION,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        appended = self.storage.append_unique_list_item(
            owner,
            self.STORAGE_KEY,
            event,
            unique_field="event_id",
            limit=1000,
        )
        if appended is not True:
            raise RuntimeError("assistant consent event could not be recorded")
        return self.status(owner)

    def status(self, context: TenantContext) -> dict[str, Any]:
        owner = require_tenant_context(context)
        events = self.storage.get(owner, self.STORAGE_KEY)
        if events is None:
            events = []
        if not isinstance(events, list):
            raise RuntimeError("assistant consent event log has an invalid shape")
        valid_events = all(
            isinstance(event, dict)
            and event.get("action") in {"GRANTED", "REVOKED"}
            and event.get("scope") == self.SCOPE
            and event.get("policy_version") == self.POLICY_VERSION
            and isinstance(event.get("event_id"), str)
            and isinstance(event.get("recorded_at"), str)
            for event in events
        )
        # Any unknown or stale event format invalidates the log for authorization.
        last = events[-1] if events and valid_events else None
        granted = bool(last and last.get("action") == "GRANTED")
        return {
            "granted": granted,
            "scope": self.SCOPE,
            "policy_version": self.POLICY_VERSION,
            "provider": "OpenAI API",
            "last_event": (
                {"action": last["action"], "recorded_at": last.get("recorded_at")}
                if last else None
            ),
        }

    def is_granted(self, context: TenantContext) -> bool:
        return self.status(context)["granted"]
