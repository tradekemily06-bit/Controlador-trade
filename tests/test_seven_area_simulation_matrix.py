from __future__ import annotations

from core.unified_intelligence import ApplicationArea
from integration.standalone_application_factory import build_standalone_application
from security.tenant_context import TenantContext


class SimulationEcosystemService:
    """Deterministic local simulation service; no broker or external provider."""

    def system_status(self):
        return {"mode": "SIMULACAO", "real_enabled": False}

    def risk_status(self):
        return {"status": "SIMULATION_ONLY"}

    def operational_observability(self):
        return {"status": "LOCAL_SIMULATION"}

    def notification_summary(self):
        return {"total": 0, "external_delivery": "NOT_CONFIGURED"}

    def notification_items(self, *, include_info=False):
        return []

    def health_alerts(self):
        return []

    def statistics(self):
        return {"records": 0, "scope": "LOCAL_SIMULATION"}

    def learning_summary(self):
        return {"attempts": [], "status": "LOCAL_SIMULATION"}

    def memory_view(self, *, limit=50):
        return []

    def connections(self):
        return {"status": "NOT_CONNECTED", "items": []}

    def saas_status(self):
        return {"status": "FOUNDATION"}

    def get_preferences(self):
        return {"status": "LOCAL_SIMULATION"}


def test_all_seven_visible_areas_route_in_local_simulation_without_execution_authority():
    application = build_standalone_application(
        ecosystem_service=SimulationEcosystemService(),
    )
    expected = [
        ApplicationArea.COMMAND_CABIN,
        ApplicationArea.ANALYSIS,
        ApplicationArea.STUDY,
        ApplicationArea.MEMORY,
        ApplicationArea.TAX_RESERVE,
        ApplicationArea.ECOSYSTEM_ASSISTANT,
        ApplicationArea.CONTROL_CENTER,
    ]

    architecture = application.architecture()
    assert architecture["architecture"] == "ONE_SHARED_INTELLIGENCE"
    assert architecture["visible_area_count"] == 7
    assert architecture["all_area_handlers_registered"] is True
    assert "decision_memory" in architecture["internal_capabilities"]
    assert [item["id"] for item in architecture["application_areas"]] == [
        area.value for area in expected
    ]

    results = [
        application.handle(area=area, task="overview", context={})
        for area in expected
    ]
    assert [result["area"] for result in results] == [area.value for area in expected]
    assert all(result["status"] == "HANDLER_REGISTERED" for result in results)
    assert all(result["execution_authorized"] is False for result in results)
    assert all(result["result"]["execution_authorized"] is False for result in results)
    assert all(result.get("order_submitted") is not True for result in results)

def test_memory_area_uses_only_the_trusted_tenant_scoped_store():
    tenant_context = TenantContext(tenant_id="tenant-a", subject_id="subject-a")

    class TenantMemoryService(SimulationEcosystemService):
        def tenant_memory_view(self, context, *, limit):
            assert context is tenant_context
            assert limit == 25
            return [{"decision_id": "decision-a"}]

        def statistics(self):
            raise AssertionError("global statistics must not leak into tenant Memory")

        def learning_summary(self):
            raise AssertionError("global learning summary must not leak into tenant Memory")

    application = build_standalone_application(
        ecosystem_service=TenantMemoryService(),
        trusted_identity="subject-a",
        strategy_trial_context=tenant_context,
    )
    result = application.handle(
        area=ApplicationArea.MEMORY,
        task="consultar histórico",
        context={"operation": "history", "limit": 25},
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert result["result"]["status"] == "TENANT_MEMORY_AVAILABLE"
    assert result["result"]["scope"] == "TENANT_SCOPED"
    assert result["result"]["records"] == [{"decision_id": "decision-a"}]
    assert result["result"]["execution_authorized"] is False


def test_memory_area_does_not_fall_back_to_local_store_when_identity_lacks_tenant_context():
    application = build_standalone_application(
        ecosystem_service=SimulationEcosystemService(),
        trusted_identity="configured-owner",
    )
    result = application.handle(
        area=ApplicationArea.MEMORY,
        task="consultar histórico",
        context={"operation": "history"},
    )

    assert result["status"] == "HANDLER_REGISTERED"
    assert result["result"]["status"] == "TRUSTED_TENANT_CONTEXT_NOT_CONFIGURED"
    assert result["result"]["records"] == []
    assert result["result"]["execution_authorized"] is False


def test_study_area_never_uses_global_statistics_or_learning_for_tenant_context():
    tenant_context = TenantContext(tenant_id="tenant-study", subject_id="subject-study")

    class TenantDecisionMemory:
        def load(self, context, *, limit):
            assert context is tenant_context
            assert limit in {100, 2000}
            return []

    class TenantStudyService(SimulationEcosystemService):
        tenant_decision_memory = TenantDecisionMemory()

        def tenant_memory_view(self, context, *, limit):
            assert context is tenant_context
            return []

        def statistics(self):
            raise AssertionError("global statistics must never be read for tenant Study")

        def learning_summary(self):
            raise AssertionError("global learning summary must never be read for tenant Study")

        def record_tenant_outcome(self, context, decision_id, outcome):
            assert context is tenant_context
            return {"decision_id": decision_id, "outcome": outcome}

    class TenantOperationLearning:
        def list_for_owner(self, context, *, limit):
            assert context is tenant_context
            assert limit == 500
            return [{"cycle_id": "cycle-a", "learning_eligible": False}]

    application = build_standalone_application(
        ecosystem_service=TenantStudyService(),
        trusted_identity="subject-study",
        strategy_trial_context=tenant_context,
        operation_learning_store=TenantOperationLearning(),
    )

    history = application.handle(
        area=ApplicationArea.STUDY,
        task="histórico",
        context={
            "operation": "decision_history",
            "tenant_context": TenantContext("local-single-user", "spoofed-subject"),
        },
    )
    outcome = application.handle(
        area=ApplicationArea.STUDY,
        task="resultado",
        context={
            "operation": "record_decision_outcome",
            "decision_id": "decision-a",
            "outcome": "LOSS",
            "tenant_context": TenantContext("local-single-user", "spoofed-subject"),
        },
    )
    overview = application.handle(
        area=ApplicationArea.STUDY,
        task="aprendizado",
        context={
            "operation": "overview",
            "tenant_context": TenantContext("local-single-user", "spoofed-subject"),
        },
    )

    assert history["result"]["statistics"]["scope"] == "TENANT_AND_SUBJECT"
    assert history["result"]["statistics"]["records_considered"] == 0
    assert outcome["result"]["statistics"]["scope"] == "TENANT_AND_SUBJECT"
    assert overview["result"]["learning"]["scope"] == "TENANT_AND_SUBJECT"
    assert overview["result"]["learning"]["records"][0]["cycle_id"] == "cycle-a"
    assert all(result["execution_authorized"] is False for result in (history, outcome, overview))


def test_analysis_statistics_and_reports_use_only_tenant_owned_decisions():
    tenant_context = TenantContext(tenant_id="tenant-analysis", subject_id="subject-analysis")

    class TenantDecisionMemory:
        def load(self, context, *, limit):
            assert context is tenant_context
            assert limit in {1000, 2000}
            return []

    class TenantAnalysisService(SimulationEcosystemService):
        tenant_decision_memory = TenantDecisionMemory()

        def statistics(self):
            raise AssertionError("global statistics must never be read for tenant Analysis")

        def decision_report(self, *, limit):
            raise AssertionError("global report must never be read for tenant Analysis")

    application = build_standalone_application(
        ecosystem_service=TenantAnalysisService(),
        trusted_identity="subject-analysis",
        strategy_trial_context=tenant_context,
    )

    statistics = application.handle(
        area=ApplicationArea.ANALYSIS,
        task="estatísticas",
        context={
            "operation": "statistics",
            "tenant_context": TenantContext("local-single-user", "spoofed-subject"),
        },
    )
    report = application.handle(
        area=ApplicationArea.ANALYSIS,
        task="relatório",
        context={
            "operation": "reports",
            "limit": 50,
            "tenant_context": TenantContext("local-single-user", "spoofed-subject"),
        },
    )

    assert statistics["result"]["statistics"]["scope"] == "TENANT_AND_SUBJECT"
    assert statistics["result"]["reporting_status"] == "TENANT_SCOPED_STATISTICS_AVAILABLE"
    assert report["result"]["reporting_status"] == "TENANT_SCOPED_DECISION_REPORT_READY"
    assert report["result"]["report"]["scope"] == "TENANT_AND_SUBJECT"
    assert statistics["execution_authorized"] is False
    assert report["execution_authorized"] is False



def test_fiscal_area_uses_tenant_fiscal_repositories_for_non_local_context():
    tenant_context = TenantContext(tenant_id="tenant-fiscal", subject_id="subject-fiscal")

    class Summary:
        def __init__(self, label):
            self.label = label

        def summary(self, owner_id):
            assert owner_id == "tenant:fiscal-owner"
            return {"source": self.label}

    class Repositories:
        owner_id = "tenant:fiscal-owner"
        reserve = Summary("tenant-reserve")
        foreign_pending = Summary("tenant-foreign")
        domestic_pending = Summary("tenant-domestic")

    class TenantFiscalFactory:
        def get(self, context):
            assert context is tenant_context
            return Repositories()

    application = build_standalone_application(
        ecosystem_service=SimulationEcosystemService(),
        trusted_identity="subject-fiscal",
        strategy_trial_context=tenant_context,
        tenant_fiscal_store_factory=TenantFiscalFactory(),
    )
    result = application.handle(
        area=ApplicationArea.TAX_RESERVE,
        task="consultar reserva",
        context={"tenant_context": TenantContext("local-single-user", "spoofed-subject")},
    )

    assert result["result"]["scope"] == "TENANT_AND_SUBJECT"
    assert result["result"]["reserve"]["source"] == "tenant-reserve"
    assert result["result"]["foreign_pending"]["source"] == "tenant-foreign"
    assert result["result"]["domestic_pending"]["source"] == "tenant-domestic"
    assert result["result"]["execution_authorized"] is False


def test_assistant_uses_tenant_scoped_fiscal_context_for_non_local_context():
    tenant_context = TenantContext(tenant_id="tenant-assistant", subject_id="subject-assistant")

    class TenantAssistant:
        def ask_tenant(self, context, factory, message, *, cid=None):
            assert context is tenant_context
            assert factory is tenant_factory
            assert message == "resuma minha reserva"
            assert cid == "conversation-1"
            return {
                "answer": "Contexto fiscal isolado.",
                "scope": "TENANT_AND_SUBJECT",
                "read_only": True,
            }

    class TenantFiscalFactory:
        pass

    tenant_factory = TenantFiscalFactory()
    application = build_standalone_application(
        ecosystem_service=SimulationEcosystemService(),
        assistant=TenantAssistant(),
        trusted_identity="subject-assistant",
        fiscal_owner_id="legacy-local-owner",
        strategy_trial_context=tenant_context,
        tenant_fiscal_store_factory=tenant_factory,
    )
    result = application.handle(
        area=ApplicationArea.ECOSYSTEM_ASSISTANT,
        task="resuma minha reserva",
        context={
            "conversation_id": "conversation-1",
            "tenant_context": TenantContext("local-single-user", "spoofed-subject"),
        },
    )

    assert result["result"]["scope"] == "TENANT_AND_SUBJECT"
    assert result["result"]["execution_authorized"] is False



def test_cabin_and_control_center_do_not_expose_global_runtime_state_to_other_tenants():
    tenant_context = TenantContext(tenant_id="tenant-ui", subject_id="subject-ui")

    class NoGlobalReadsService(SimulationEcosystemService):
        def system_status(self):
            raise AssertionError("global system status must not be read for another tenant")

        def risk_status(self):
            raise AssertionError("global risk status must not be read for another tenant")

        def operational_observability(self):
            raise AssertionError("global operational telemetry must not be read for another tenant")

        def notification_summary(self):
            raise AssertionError("global notification summary must not be read for another tenant")

        def notification_items(self, *, include_info=False):
            raise AssertionError("global notification items must not be read for another tenant")

        def health_alerts(self):
            raise AssertionError("global health alerts must not be read for another tenant")

        def connections(self):
            raise AssertionError("global provider connections must not be read for another tenant")

        def get_preferences(self):
            raise AssertionError("global preferences must not be read for another tenant")

    application = build_standalone_application(
        ecosystem_service=NoGlobalReadsService(),
        trusted_identity="subject-ui",
        strategy_trial_context=tenant_context,
    )
    cabin = application.handle(
        area=ApplicationArea.COMMAND_CABIN,
        task="overview",
        context={"tenant_context": TenantContext("local-single-user", "spoofed-subject")},
    )
    center = application.handle(
        area=ApplicationArea.CONTROL_CENTER,
        task="overview",
        context={"tenant_context": TenantContext("local-single-user", "spoofed-subject")},
    )

    assert cabin["result"]["status"] == "TENANT_SCOPED_OPERATIONAL_TELEMETRY_NOT_CONNECTED"
    assert cabin["result"]["notification_items"] == []
    assert center["result"]["status"] == "TENANT_SCOPED_CENTRAL_SERVICES_NOT_CONNECTED"
    assert center["result"]["connections"]["items"] == []
    assert center["result"]["preferences"]["status"] == "TENANT_SCOPED_NOT_CONNECTED"
    assert cabin["execution_authorized"] is False
    assert center["execution_authorized"] is False


def test_cabin_and_control_center_fail_closed_for_non_local_tenant_context():
    tenant_context = TenantContext(tenant_id="tenant-ops", subject_id="subject-ops")

    class GlobalReadersMustNotBeCalled(SimulationEcosystemService):
        def system_status(self):
            raise AssertionError("global system status must not be exposed to another tenant")

        def risk_status(self):
            raise AssertionError("global risk status must not be exposed to another tenant")

        def operational_observability(self):
            raise AssertionError("global operations must not be exposed to another tenant")

        def notification_summary(self):
            raise AssertionError("global notifications must not be exposed to another tenant")

        def notification_items(self, *, include_info=False):
            raise AssertionError("global notification items must not be exposed to another tenant")

        def health_alerts(self):
            raise AssertionError("global health alerts must not be exposed to another tenant")

        def connections(self):
            raise AssertionError("global connections must not be exposed to another tenant")

        def get_preferences(self):
            raise AssertionError("global preferences must not be exposed to another tenant")

    application = build_standalone_application(
        ecosystem_service=GlobalReadersMustNotBeCalled(),
        trusted_identity="subject-ops",
        strategy_trial_context=tenant_context,
    )

    cabin = application.handle(
        area=ApplicationArea.COMMAND_CABIN,
        task="overview",
        context={},
    )
    center = application.handle(
        area=ApplicationArea.CONTROL_CENTER,
        task="overview",
        context={},
    )

    assert cabin["result"]["status"] == "TENANT_SCOPED_OPERATIONAL_TELEMETRY_NOT_CONNECTED"
    assert cabin["result"]["notification_items"] == []
    assert cabin["result"]["execution_authorized"] is False
    assert center["result"]["status"] == "TENANT_SCOPED_CENTRAL_SERVICES_NOT_CONNECTED"
    assert center["result"]["connections"]["items"] == []
    assert center["result"]["preferences"]["status"] == "TENANT_SCOPED_NOT_CONNECTED"
    assert center["result"]["execution_authorized"] is False
    assert cabin["execution_authorized"] is False
    assert center["execution_authorized"] is False
