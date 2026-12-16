from __future__ import annotations

from core.p128_learning_source_gate import (
    LearningSource, LearningSourceStatus, LearningSourceType,
)
from core.unified_intelligence import ApplicationArea
from integration.standalone_application_factory import build_standalone_application
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_learning_state import TenantScopedLearningStateStore


class _GlobalLearningMustNotBeRead:
    senior_context = None

    def learning_summary(self):
        raise AssertionError("remote Study must not read the process-global learning summary")

    def learning_sources_view(self):
        raise AssertionError("remote Study must not read global learning sources")

    def learning_resources_view(self):
        raise AssertionError("remote Study must not read global learning resources")

    def learning_observations_view(self):
        raise AssertionError("remote Study must not read global observations")

    def learning_activities_view(self):
        raise AssertionError("remote Study must not read global activities")


def test_remote_study_sources_are_loaded_from_verified_tenant_store(tmp_path):
    owner = TenantContext("tenant-a", "subject-a")
    store = TenantScopedLearningStateStore(
        SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    )
    source = LearningSource(
        source_id="source-a",
        source_type=LearningSourceType.LINK,
        uri="https://example.com/study",
        status=LearningSourceStatus.QUARANTINED,
        operation_eligible=False,
    )
    store.save(
        owner,
        sources={"source-a": source},
        resources={},
        observations=[],
        activities={},
        attempts=[],
    )
    app = build_standalone_application(
        ecosystem_service=_GlobalLearningMustNotBeRead(),
        trusted_identity="remote-user",
        tenant_learning_state_store=store,
    )

    response = app.handle(
        area=ApplicationArea.STUDY,
        task="read sources",
        context={
            "operation": "sources",
            "verified_tenant_context": owner,
        },
    )

    result = response["result"]
    assert result["learning_sources"][0]["source_id"] == "source-a"
    assert response["execution_authorized"] is False


def test_remote_study_fails_closed_without_tenant_store(tmp_path):
    owner = TenantContext("tenant-a", "subject-a")
    app = build_standalone_application(
        ecosystem_service=_GlobalLearningMustNotBeRead(),
        trusted_identity="remote-user",
    )

    response = app.handle(
        area=ApplicationArea.STUDY,
        task="read sources",
        context={
            "operation": "sources",
            "verified_tenant_context": owner,
        },
    )

    assert response["result"]["status"] == "TENANT_STUDY_STORE_NOT_CONNECTED"
    assert response["execution_authorized"] is False
