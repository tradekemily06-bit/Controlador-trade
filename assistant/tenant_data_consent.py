from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4
from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import TenantAtomicListStorage, require_tenant_context


class TenantAssistantDataConsentStore:
    """Tenant/subject-scoped bounded event history for external AI data consent."""

    STORAGE_KEY = "assistant.external_data_consent.events.v1"
    POLICY_VERSION = "2026-12-15-v4"
    SCOPE = "fiscal_context_and_recent_conversation_to_openai"

    def __init__(self, storage: Any) -> None:
        if not isinstance(storage, TenantAtomicListStorage):
            raise TypeError("assistant consent storage must implement atomic tenant list storage")
        self.storage = storage

    @classmethod
    def policy(cls) -> dict[str, str]:
        return {
            "policy_version": cls.POLICY_VERSION,
            "scope": cls.SCOPE,
            "provider": "OpenAI API",
            "provider_data_controls_url": "https://developers.openai.com/api/docs/guides/your-data",
            "disclosure": (
                "Ao aceitar, você autoriza o envio à OpenAI API do contexto fiscal "
                "individual preparado pelo Controlador e das mensagens recentes desta "
                "conversa para gerar respostas. O envio é limitado ao seu tenant e "
                "usuário autenticados. Segundo a documentação da OpenAI, dados da API "
                "não são usados para treinar modelos por padrão, salvo se a organização "
                "ou projeto tiver optado explicitamente por compartilhar dados; para Chat "
                "Completions, logs de monitoramento de abuso podem reter conteúdo por até 30 dias, "
                "salvo controles aprovados e exceções descritas pelo provedor. O Controlador "
                "envia store=false para não salvar a completion para recuperação posterior; "
                "isso não desativa os logs de monitoramento de abuso. O Controlador "
                "mantém no máximo os 1.000 eventos de consentimento mais recentes por usuário. "
                "Revogar "
                "bloqueia novas solicitações; não desfaz processamento já realizado, "
                "não apaga o histórico local e não cancela solicitações já iniciadas. "
                "Leia os controles de dados do provedor antes de consentir."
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
            and event.get("provider") == "OpenAI API"
            and isinstance(event.get("policy_version"), str)
            and bool(event.get("policy_version"))
            and isinstance(event.get("event_id"), str)
            and bool(event.get("event_id"))
            and isinstance(event.get("recorded_at"), str)
            and bool(event.get("recorded_at"))
            for event in events
        )
        # Any unknown or stale event format invalidates the log for authorization.
        last = events[-1] if events and valid_events else None
        granted = bool(
            last
            and last.get("policy_version") == self.POLICY_VERSION
            and last.get("action") == "GRANTED"
        )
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
