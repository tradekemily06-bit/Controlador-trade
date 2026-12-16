from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from core.learning_content import (
    ContentType, LearningActivity, LearningAttempt, LearningObservation,
    LearningResource, LearningStatus,
)
from core.p128_learning_source_gate import (
    LearningSource, LearningSourceStatus, LearningSourceType,
)
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_learning_state import TenantScopedLearningStateStore


def _snapshot():
    source = LearningSource(
        source_id="source-1",
        source_type=LearningSourceType.LINK,
        uri="https://example.com/study",
        status=LearningSourceStatus.VALIDATED,
        content_verified=True,
        security_checked=True,
        operation_eligible=False,
    )
    resource = LearningResource(
        resource_id="resource-1",
        title="Market structure",
        content_type=ContentType.ARTICLE,
        status=LearningStatus.ANALYZED,
        tags=("market-structure",),
    )
    activity = LearningActivity(
        activity_id="activity-1",
        prompt="Identify the trend",
        expected_concepts=("trend",),
        difficulty="BASIC",
    )
    observation = LearningObservation(
        resource_id="resource-1",
        statement="A higher high followed by a higher low can indicate an uptrend.",
        concepts=("trend",),
        evidence="Study note",
        confidence=0.8,
        validated=False,
    )
    attempt = LearningAttempt(
        activity_id="activity-1",
        answer="Higher highs and higher lows",
        correct=None,
        feedback="Pending review",
    )
    return {
        "sources": {source.source_id: source},
        "resources": {resource.resource_id: resource},
        "observations": [observation],
        "activities": {activity.activity_id: activity},
        "attempts": [attempt],
    }


def test_learning_state_is_scoped_by_tenant_and_subject(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-a", "subject-b")
    other_tenant = TenantContext("tenant-b", "subject-a")

    store.save(owner_a, **_snapshot())

    loaded = store.load(owner_a)
    assert list(loaded["sources"]) == ["source-1"]
    assert list(loaded["resources"]) == ["resource-1"]
    assert loaded["observations"][0].resource_id == "resource-1"
    assert list(loaded["activities"]) == ["activity-1"]
    assert loaded["attempts"][0].activity_id == "activity-1"
    assert store.load(owner_b) == {
        "sources": {}, "resources": {}, "observations": [],
        "activities": {}, "attempts": [],
    }
    assert store.load(other_tenant)["resources"] == {}


def test_replaying_same_learning_snapshot_is_idempotent(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()

    store.save(owner, **snapshot)
    store.save(owner, **snapshot)

    loaded = store.load(owner)
    assert len(loaded["observations"]) == 1
    assert len(loaded["attempts"]) == 1


def test_concurrent_learning_snapshots_do_not_duplicate_events(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: store.save(owner, **snapshot), range(24)))

    loaded = store.load(owner)
    assert len(loaded["observations"]) == 1
    assert len(loaded["attempts"]) == 1
    assert len(loaded["resources"]) == 1


def test_learning_state_requires_explicit_trusted_context(tmp_path):
    store = TenantScopedLearningStateStore(
        SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    )

    try:
        store.load(None)
    except PermissionError as error:
        assert "trusted tenant context" in str(error)
    else:
        raise AssertionError("missing tenant context must be rejected")


def test_readiness_does_not_claim_production_or_execution_authority(tmp_path):
    store = TenantScopedLearningStateStore(
        SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    )

    readiness = store.readiness()

    assert readiness["tenant_context_required"] is True
    assert readiness["legacy_data_migrated"] is False
    assert readiness["production_durable"] is False
    assert readiness["production_ready"] is False
    assert readiness["execution_authorized"] is False


def test_new_identical_attempt_is_preserved_as_a_distinct_event(tmp_path):
    store = TenantScopedLearningStateStore(
        SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    )
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()

    store.save(owner, **snapshot)
    snapshot["attempts"].append(snapshot["attempts"][0])
    store.save(owner, **snapshot)

    assert len(store.load(owner)["attempts"]) == 2
