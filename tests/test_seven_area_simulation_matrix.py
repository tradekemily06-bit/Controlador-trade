from __future__ import annotations

from core.unified_intelligence import ApplicationArea
from integration.standalone_application_factory import build_standalone_application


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
    assert architecture["all_area_handlers_connected"] is True
    assert "decision_memory" in architecture["internal_capabilities"]
    assert [item["id"] for item in architecture["application_areas"]] == [
        area.value for area in expected
    ]

    results = [
        application.handle(area=area, task="overview", context={})
        for area in expected
    ]
    assert [result["area"] for result in results] == [area.value for area in expected]
    assert all(result["status"] == "CONNECTED" for result in results)
    assert all(result["execution_authorized"] is False for result in results)
    assert all(result["result"]["execution_authorized"] is False for result in results)
    assert all(result.get("order_submitted") is not True for result in results)
