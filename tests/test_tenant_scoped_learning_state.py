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
        event_id="observation-event-1",
    )
    attempt = LearningAttempt(
        activity_id="activity-1",
        answer="Higher highs and higher lows",
        correct=None,
        feedback="Pending review",
        event_id="attempt-event-1",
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
    assert loaded["observations"][0].event_id == "observation-event-1"
    assert list(loaded["activities"]) == ["activity-1"]
    assert loaded["attempts"][0].activity_id == "activity-1"
    assert loaded["attempts"][0].event_id == "attempt-event-1"

    store.save(owner_a, **loaded)
    round_tripped = store.load(owner_a)
    assert round_tripped["observations"][0].event_id == "observation-event-1"
    assert round_tripped["attempts"][0].event_id == "attempt-event-1"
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
    snapshot["attempts"].append(LearningAttempt(
        activity_id="activity-1", answer="Higher highs and higher lows",
        correct=None, feedback="Pending review", event_id="attempt-event-2",
    ))
    store.save(owner, **snapshot)

    assert len(store.load(owner)["attempts"]) == 2


def test_concurrent_identical_events_with_distinct_source_ids_are_both_preserved(tmp_path):
    store = TenantScopedLearningStateStore(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()
    first = snapshot["observations"][0]
    second = LearningObservation(
        resource_id=first.resource_id, statement=first.statement,
        concepts=first.concepts, evidence=first.evidence,
        confidence=first.confidence, validated=first.validated,
        event_id="observation-event-2",
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda item: store.save(
            owner, sources=snapshot["sources"], resources=snapshot["resources"],
            observations=[item], activities=snapshot["activities"], attempts=[],
        ), [first, second]))

    loaded = store.load(owner)
    assert len(loaded["observations"]) == 2
    assert {item.event_id for item in loaded["observations"]} == {
        "observation-event-1", "observation-event-2"
    }


def test_reusing_event_id_with_different_payload_is_rejected(tmp_path):
    store = TenantScopedLearningStateStore(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()
    store.save(owner, **snapshot)
    original = snapshot["attempts"][0]
    conflicting = LearningAttempt(
        activity_id=original.activity_id, answer="Different answer",
        correct=True, feedback="Changed", event_id=original.event_id,
    )

    try:
        store.save(
            owner, sources=snapshot["sources"], resources=snapshot["resources"],
            observations=snapshot["observations"], activities=snapshot["activities"],
            attempts=[conflicting],
        )
    except ValueError as error:
        assert "event_id already exists with different content" in str(error)
    else:
        raise AssertionError("reusing an event ID with different content must fail")


def test_tenant_learning_store_rejects_events_without_source_ids(tmp_path):
    store = TenantScopedLearningStateStore(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()
    snapshot["observations"] = [LearningObservation(
        resource_id="resource-1", statement="Same note", event_id=None,
    )]

    try:
        store.save(owner, **snapshot)
    except ValueError as error:
        assert "stable source event_id" in str(error)
    else:
        raise AssertionError("tenant events without stable source IDs must fail closed")
    assert store.load(owner)["resources"] == {}


def test_conflicting_duplicate_event_ids_are_rejected_before_any_writes(tmp_path):
    store = TenantScopedLearningStateStore(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()
    first = snapshot["observations"][0]
    conflicting = LearningObservation(
        resource_id=first.resource_id, statement="Different statement",
        event_id=first.event_id,
    )

    try:
        store.save(
            owner, sources=snapshot["sources"], resources=snapshot["resources"],
            observations=[first, conflicting], activities=snapshot["activities"],
            attempts=snapshot["attempts"],
        )
    except ValueError as error:
        assert "event_id reused with different content in one batch" in str(error)
    else:
        raise AssertionError("conflicting duplicate event IDs must fail before writes")

    assert store.load(owner)["resources"] == {}


def test_learning_save_rolls_back_all_collections_on_existing_event_conflict(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner = TenantContext("tenant-a", "subject-a")
    original = _snapshot()
    store.save(owner, **original)
    new_resource = LearningResource(
        resource_id="resource-new", title="Must roll back",
        content_type=ContentType.ARTICLE, status=LearningStatus.ANALYZED,
    )
    conflict = LearningAttempt(
        activity_id="activity-1", answer="Different answer", correct=True,
        feedback="Conflict", event_id="attempt-event-1",
    )
    try:
        store.save(owner, sources=original["sources"],
                   resources={**original["resources"], "resource-new": new_resource},
                   observations=original["observations"], activities=original["activities"],
                   attempts=[conflict])
    except ValueError as error:
        assert "event_id already exists with different content" in str(error)
    else:
        raise AssertionError("event conflict must abort the complete batch")
    loaded = store.load(owner)
    assert set(loaded["resources"]) == {"resource-1"}
    assert loaded["attempts"][0].answer == original["attempts"][0].answer


def test_learning_save_rejects_unknown_resource_reference_before_any_write(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()
    orphan = LearningObservation(resource_id="missing", statement="Orphan", event_id="orphan-event")
    try:
        store.save(owner, sources=snapshot["sources"], resources=snapshot["resources"],
                   observations=[orphan], activities=snapshot["activities"], attempts=snapshot["attempts"])
    except ValueError as error:
        assert "unknown resource" in str(error)
    else:
        raise AssertionError("unknown references must fail before storage writes")
    assert store.load(owner)["resources"] == {}
    assert store.load(owner)["attempts"] == []


def test_learning_save_rejects_nan_before_any_write(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner = TenantContext("tenant-a", "subject-a")
    snapshot = _snapshot()
    invalid = LearningObservation(resource_id="resource-1", statement="NaN",
                                  confidence=float("nan"), event_id="nan-event")
    try:
        store.save(owner, sources=snapshot["sources"], resources=snapshot["resources"],
                   observations=[invalid], activities=snapshot["activities"], attempts=snapshot["attempts"])
    except ValueError:
        pass
    else:
        raise AssertionError("NaN must be rejected before writes")
    assert store.load(owner)["resources"] == {}
    assert store.load(owner)["attempts"] == []


def test_atomic_learning_batch_preserves_subject_isolation(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    store = TenantScopedLearningStateStore(storage)
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-a", "subject-b")
    store.save(owner_a, **_snapshot())
    assert store.load(owner_b)["resources"] == {}
    assert store.load(owner_b)["attempts"] == []
