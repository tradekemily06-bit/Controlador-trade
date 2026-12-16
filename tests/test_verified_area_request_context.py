from __future__ import annotations

import pytest

from core.unified_intelligence import ApplicationArea
from integration.standalone_application_factory import build_standalone_application
from security.tenant_context import TenantContext


class _GlobalServiceMustNotBeRead:
    senior_context = None

    def system_status(self):
        raise AssertionError("remote Cabine must not read process-global status")

    def risk_status(self):
        raise AssertionError("remote Cabine must not read process-global risk")

    def operational_observability(self):
        raise AssertionError("remote Cabine must not read process-global operations")

    def notification_summary(self):
        raise AssertionError("remote Cabine must not read process-global notifications")

    def notification_items(self, *, include_info=False):
        raise AssertionError("remote Cabine must not read process-global notification items")

    def health_alerts(self):
        raise AssertionError("remote Cabine must not read process-global health alerts")

    def connections(self):
        raise AssertionError("remote Central must not read process-global connections")

    def saas_status(self):
        raise AssertionError("remote Central must not read process-global SaaS status")

    def get_preferences(self):
        raise AssertionError("remote Central must not read process-global preferences")


class _Assistant:
    def __init__(self):
        self.contexts = []

    def ask_tenant(self, context, fiscal_factory, task, *, cid=None):
        self.contexts.append(context)
        return {"status": "TENANT_ASSISTANT_CALLED", "execution_authorized": False}


class _FiscalFactory:
    def get(self, context):
        return object()


def _application(assistant=None):
    local = TenantContext("local-single-user", "local-user")
    return build_standalone_application(
        ecosystem_service=_GlobalServiceMustNotBeRead(),
        trusted_identity="local-user",
        trusted_tenant_context=local,
        strategy_trial_context=local,
        assistant=assistant,
        fiscal_owner_id="local-owner",
        tenant_fiscal_store_factory=_FiscalFactory(),
        remote_access_required=True,
    )


def test_cabin_uses_verified_request_context_instead_of_local_runtime_context():
    app = _application()
    remote = TenantContext("tenant-remote", "subject-remote")

    response = app.handle(
        area=ApplicationArea.COMMAND_CABIN,
        task="overview",
        context={"verified_tenant_context": remote, "tenant_context": remote},
    )

    assert response["result"]["status"] == "TENANT_SCOPED_OPERATIONAL_TELEMETRY_NOT_CONNECTED"
    assert response["execution_authorized"] is False


def test_central_uses_verified_request_context_instead_of_local_runtime_context():
    app = _application()
    remote = TenantContext("tenant-remote", "subject-remote")

    response = app.handle(
        area=ApplicationArea.CONTROL_CENTER,
        task="overview",
        context={"verified_tenant_context": remote, "tenant_context": remote},
    )

    assert response["result"]["status"] == "TENANT_SCOPED_CENTRAL_SERVICES_NOT_CONNECTED"
    assert response["execution_authorized"] is False


def test_assistant_uses_verified_request_context_instead_of_local_runtime_context():
    assistant = _Assistant()
    app = _application(assistant=assistant)
    remote = TenantContext("tenant-remote", "subject-remote")

    response = app.handle(
        area=ApplicationArea.ECOSYSTEM_ASSISTANT,
        task="explain a concept",
        context={"verified_tenant_context": remote, "tenant_context": remote},
    )

    assert assistant.contexts == [remote]
    assert response["result"]["status"] == "TENANT_ASSISTANT_CALLED"
    assert response["execution_authorized"] is False


class _TenantMemoryStore:
    def __init__(self):
        self.contexts = []

    def load(self, context, *, limit=2000):
        self.contexts.append(context)
        return []


class _MemoryService(_GlobalServiceMustNotBeRead):
    def __init__(self):
        self.tenant_decision_memory = _TenantMemoryStore()
        self.memory_contexts = []

    def tenant_memory_view(self, context, *, limit=100):
        self.memory_contexts.append(context)
        return []


def test_memory_uses_verified_request_context_instead_of_local_runtime_context():
    local = TenantContext("local-single-user", "local-user")
    remote = TenantContext("tenant-remote", "subject-remote")
    service = _MemoryService()
    app = build_standalone_application(
        ecosystem_service=service,
        trusted_identity="local-user",
        trusted_tenant_context=local,
        strategy_trial_context=local,
    )

    response = app.handle(
        area=ApplicationArea.MEMORY,
        task="overview",
        context={"operation": "overview", "verified_tenant_context": remote},
    )

    assert service.memory_contexts == [remote]
    assert response["result"]["status"] == "TENANT_MEMORY_AVAILABLE"
    assert response["execution_authorized"] is False


@pytest.mark.parametrize(
    "area",
    [
        ApplicationArea.COMMAND_CABIN,
        ApplicationArea.ANALYSIS,
        ApplicationArea.STUDY,
        ApplicationArea.MEMORY,
        ApplicationArea.TAX_RESERVE,
        ApplicationArea.ECOSYSTEM_ASSISTANT,
        ApplicationArea.CONTROL_CENTER,
    ],
)
def test_all_seven_remote_areas_fail_closed_without_verified_request_context(area):
    app = _application(assistant=_Assistant())
    untrusted_payload_context = TenantContext("tenant-attacker", "subject-attacker")

    response = app.handle(
        area=area,
        task="overview",
        context={"tenant_context": untrusted_payload_context},
    )

    assert response["result"]["status"] == "VERIFIED_REQUEST_TENANT_CONTEXT_REQUIRED"
    assert response["execution_authorized"] is False


@pytest.mark.parametrize(
    "area",
    [
        ApplicationArea.COMMAND_CABIN,
        ApplicationArea.ANALYSIS,
        ApplicationArea.STUDY,
        ApplicationArea.MEMORY,
        ApplicationArea.TAX_RESERVE,
        ApplicationArea.ECOSYSTEM_ASSISTANT,
        ApplicationArea.CONTROL_CENTER,
    ],
)
def test_all_seven_remote_areas_reject_local_single_user_context(area):
    app = _application(assistant=_Assistant())
    local_context = TenantContext("local-single-user", "local-user")

    response = app.handle(
        area=area,
        task="overview",
        context={"verified_tenant_context": local_context},
    )

    assert response["result"]["status"] == "VERIFIED_REQUEST_TENANT_CONTEXT_REQUIRED"
    assert response["execution_authorized"] is False
