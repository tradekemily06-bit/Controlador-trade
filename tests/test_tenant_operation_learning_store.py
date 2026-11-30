from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from analysis.tenant_operation_learning_store import TenantOperationLearningStore
from core.operation_learning_journal import (
    InvestigationQuestion,
    OperationLearningNote,
    OperationOutcome,
)
from core.p49_outcome_reconciliation import OutcomeReconciliation, ReconciliationState
from security.tenant_context import TenantContext


@dataclass(frozen=True)
class Handoff:
    cycle_id: str
    note: OperationLearningNote
    evidence: object | None = None
    learning_eligible: bool = False


@dataclass(frozen=True)
class Outcome:
    cycle_id: str
    outcome: str
    financial_result: float | None
    observed_at: datetime


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    reconciliation: OutcomeReconciliation
    handoff: Handoff
    execution_authorized: bool = False


def _result(cycle_id="cycle-1", state=ReconciliationState.MATCHED):
    note = OperationLearningNote(
        note_id=f"note-{cycle_id}",
        outcome=OperationOutcome.WIN,
        what_happened="Observed positive close",
        why_assessment="Caller supplied result; not authenticated",
        market_context="EURUSD M5",
        evidence=("caller observation",),
        questions=(InvestigationQuestion("q1", "evidence", "What proves this?"),),
        lessons=("Keep this as investigation only",),
    )
    return Result(
        outcome=Outcome(cycle_id, "WIN", 12.5, datetime.now(timezone.utc)),
        reconciliation=OutcomeReconciliation(cycle_id, state, "explicit fields compared"),
        handoff=Handoff(cycle_id, note),
    )


def test_matched_caller_result_is_durable_but_never_learning_eligible(tmp_path):
    store = TenantOperationLearningStore(tmp_path / "tenant-evidence.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")

    saved = store.record_post_demo_result(owner, _result())

    assert saved["status"] == "RECORDED"
    assert saved["learning_eligible"] is False
    records = store.list_for_owner(owner)
    assert len(records) == 1
    assert records[0]["payload"]["record_class"] == "INVESTIGATION_ONLY_UNVERIFIED"
    assert records[0]["execution_authorized"] is False


def test_same_cycle_retry_is_idempotent_and_conflicting_cycle_is_rejected(tmp_path):
    store = TenantOperationLearningStore(tmp_path / "tenant-evidence.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    original = _result()

    first = store.record_post_demo_result(owner, original)
    retry = store.record_post_demo_result(owner, original)

    assert retry["status"] == "IDEMPOTENT_REPLAY"
    assert retry["record_hash"] == first["record_hash"]
    with pytest.raises(ValueError, match="immutable"):
        store.record_post_demo_result(owner, _result(state=ReconciliationState.UNVERIFIED))


def test_learning_journal_isolated_by_tenant_and_subject(tmp_path):
    store = TenantOperationLearningStore(tmp_path / "tenant-evidence.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    other = TenantContext("tenant-b", "subject-b")

    store.record_post_demo_result(owner, _result())

    assert len(store.list_for_owner(owner)) == 1
    assert store.list_for_owner(other) == []


def test_append_only_hash_chain_links_each_owner_record(tmp_path):
    store = TenantOperationLearningStore(tmp_path / "tenant-evidence.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    store.record_post_demo_result(owner, _result("cycle-1"))
    store.record_post_demo_result(owner, _result("cycle-2"))

    records = store.list_for_owner(owner, limit=10)
    chronological = list(reversed(records))
    assert chronological[0]["previous_hash"] is None
    assert chronological[1]["previous_hash"] == chronological[0]["record_hash"]


def test_records_cannot_be_updated_or_deleted(tmp_path):
    import sqlite3

    database = tmp_path / "tenant-evidence.sqlite3"
    store = TenantOperationLearningStore(database)
    owner = TenantContext("tenant-a", "subject-a")
    store.record_post_demo_result(owner, _result())

    with sqlite3.connect(database) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "UPDATE tenant_operation_learning SET payload_json='{}' WHERE cycle_id='cycle-1'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "DELETE FROM tenant_operation_learning WHERE cycle_id='cycle-1'"
            )


def test_hash_chain_read_detects_tampering_if_database_triggers_are_bypassed(tmp_path):
    import sqlite3

    database = tmp_path / "tenant-evidence.sqlite3"
    store = TenantOperationLearningStore(database)
    owner = TenantContext("tenant-a", "subject-a")
    store.record_post_demo_result(owner, _result())

    with sqlite3.connect(database) as db:
        db.execute("DROP TRIGGER tenant_operation_learning_no_update")
        db.execute(
            "UPDATE tenant_operation_learning SET payload_json='{}' WHERE cycle_id='cycle-1'"
        )

    with pytest.raises(RuntimeError, match="hash chain integrity"):
        store.list_for_owner(owner)


def test_limited_history_still_verifies_the_full_preceding_hash_chain(tmp_path):
    store = TenantOperationLearningStore(tmp_path / "tenant-evidence.sqlite3")
    owner = TenantContext("tenant-a", "subject-a")
    for index in range(4):
        store.record_post_demo_result(owner, _result(f"cycle-{index}"))

    records = store.list_for_owner(owner, limit=2)
    assert [item["cycle_id"] for item in records] == ["cycle-3", "cycle-2"]


def test_hash_chain_detects_tampering_of_indexed_metadata(tmp_path):
    import sqlite3

    database = tmp_path / "tenant-evidence.sqlite3"
    store = TenantOperationLearningStore(database)
    owner = TenantContext("tenant-a", "subject-a")
    store.record_post_demo_result(owner, _result())

    with sqlite3.connect(database) as db:
        db.execute("DROP TRIGGER tenant_operation_learning_no_update")
        db.execute(
            "UPDATE tenant_operation_learning SET note_id='forged-note' WHERE cycle_id='cycle-1'"
        )

    with pytest.raises(RuntimeError, match="hash chain integrity"):
        store.list_for_owner(owner)


def test_shared_storage_injection_routes_operation_learning_record_and_history():
    class SharedStorage:
        def __init__(self):
            self.record_args = None

        def record_post_demo_result(self, owner, **kwargs):
            self.record_args = (owner.tenant_id, kwargs)
            return {"status": "RECORDED", "record_hash": "a" * 64,
                    "learning_eligible": False, "execution_authorized": False}

        def list_for_owner(self, owner):
            return []

    shared = SharedStorage()
    store = TenantOperationLearningStore(storage=shared)
    owner = TenantContext("tenant-shared", "subject-a")
    result = store.record_post_demo_result(owner, _result("shared-cycle"))
    assert result["status"] == "RECORDED"
    assert shared.record_args[0] == owner.tenant_id
    assert shared.record_args[1]["cycle_id"] == "shared-cycle"
    assert store.list_for_owner(owner) == []
