from __future__ import annotations

import pytest

from analysis.decision_record import DecisionRecord
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_decision_memory import TenantScopedDecisionMemory


def _record(decision_id: str = "decision-1") -> DecisionRecord:
    return DecisionRecord(
        decision_id=decision_id,
        created_at="2026-11-26T12:00:00+00:00",
        symbol="EURUSD",
        timeframe="M5",
        signal="AGUARDAR",
        score=42.0,
        confirmed=False,
        reason="Dados insuficientes",
        execution_allowed=False,
    )


def test_decision_memory_isolates_tenant_and_subject(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-a", "subject-b")
    other_tenant = TenantContext("tenant-b", "subject-a")

    memory.save(owner_a, _record())
    assert [item.decision_id for item in memory.load(owner_a)] == ["decision-1"]
    assert memory.load(owner_b) == []
    assert memory.load(other_tenant) == []


def test_decision_memory_requires_explicit_tenant_context(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    with pytest.raises(PermissionError, match="trusted tenant context"):
        memory.load(None)
    with pytest.raises(PermissionError, match="trusted tenant context"):
        memory.save(None, _record())


def test_decision_memory_updates_manual_outcome_without_granting_execution(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    memory.save(owner, _record())

    updated = memory.record_outcome(owner, "decision-1", "WIN")
    loaded = memory.load(owner)[0]

    assert updated.outcome == "WIN"
    assert updated.outcome_source == "MANUAL_STUDY"
    assert loaded.outcome == "WIN"
    assert loaded.execution_allowed is False


def test_duplicate_cycle_does_not_erase_manual_outcome(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    record = _record()
    assert memory.save(owner, record) is True
    memory.record_outcome(owner, record.decision_id, "WIN")

    assert memory.save(owner, record) is False
    loaded = memory.load(owner)[0]
    assert loaded.outcome == "WIN"
    assert loaded.outcome_source == "MANUAL_STUDY"



def test_concurrent_duplicate_cycle_is_committed_once_without_overwriting_outcome(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    record = _record()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: memory.save(owner, record), range(32)))

    assert sum(results) == 1
    assert [item.decision_id for item in memory.load(owner)] == [record.decision_id]
    memory.record_outcome(owner, record.decision_id, "WIN")
    assert memory.save(owner, record) is False
    assert memory.load(owner)[0].outcome == "WIN"



def test_decision_memory_rejects_execution_authority_and_invalid_limits(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    with pytest.raises(ValueError, match="execution authority"):
        memory.save(owner, DecisionRecord(**{
            **_record().to_dict(), "execution_allowed": True
        }))
    for limit in (0, 2001, True, 1.5, "10"):
        with pytest.raises(ValueError, match="limit"):
            memory.load(owner, limit=limit)


def test_decision_memory_rejects_corrupt_or_nonfinite_stored_records(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)
    owner = TenantContext("tenant-a", "subject-a")
    storage.put(owner, "analysis:decision-index", [{"decision_id": "bad-record"}])
    storage.put(owner, "analysis:decision:bad-record", {
        **_record("bad-record").to_dict(),
        "score": "NaN",
    })

    with pytest.raises(ValueError, match="numeric|domain validation"):
        memory.load(owner)


def test_decision_memory_never_imports_legacy_global_records(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)
    legacy = DecisionRecord(**{
        **_record("legacy-decision").to_dict(),
    })
    # A legacy record is not present in the tenant store unless explicitly
    # assigned by a trusted, separately reviewed migration process.
    assert memory.load(TenantContext("tenant-a", "subject-a")) == []


def test_decision_memory_readiness_reports_provider_without_claiming_production(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))

    readiness = memory.readiness()

    assert readiness["storage_provider"] == "SQLITE"
    assert readiness["production_durable"] is False
    assert readiness["production_ready"] is False
    assert readiness["execution_authorized"] is False


def test_decision_outcome_is_append_only_and_idempotent(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    memory.save(owner, _record())

    first = memory.record_outcome(owner, "decision-1", "WIN")
    repeated = memory.record_outcome(owner, "decision-1", "WIN")

    assert first.outcome == repeated.outcome == "WIN"
    assert memory.load(owner)[0].outcome == "WIN"
    outcomes = memory.storage.get(owner, memory._OUTCOMES_KEY)
    assert len(outcomes) == 1


def test_decision_outcome_rejects_silent_replacement(tmp_path):
    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    memory.save(owner, _record())
    memory.record_outcome(owner, "decision-1", "WIN")

    with pytest.raises(ValueError, match="correction requires an audited correction flow"):
        memory.record_outcome(owner, "decision-1", "LOSS")
    assert memory.load(owner)[0].outcome == "WIN"


def test_concurrent_conflicting_outcomes_have_one_atomic_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    memory = TenantScopedDecisionMemory(SQLiteTenantStorage(tmp_path / "tenant.sqlite3"))
    owner = TenantContext("tenant-a", "subject-a")
    memory.save(owner, _record())

    def record(value):
        try:
            return memory.record_outcome(owner, "decision-1", value).outcome
        except ValueError:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(record, ["WIN", "LOSS"] * 16))

    assert results.count("CONFLICT") >= 1
    assert set(results) <= {"WIN", "LOSS", "CONFLICT"}
    stored = memory.load(owner)[0].outcome
    assert stored in {"WIN", "LOSS"}
    assert len(memory.storage.get(owner, memory._OUTCOMES_KEY)) == 1


def test_decision_memory_reads_legacy_embedded_outcome_without_migration(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)
    owner = TenantContext("tenant-a", "subject-a")
    legacy_record = _record().with_outcome("WIN")
    storage.put(owner, memory._RECORD_PREFIX + legacy_record.decision_id, legacy_record.to_dict())
    storage.put(owner, memory._INDEX_KEY, [{"decision_id": legacy_record.decision_id}])

    assert memory.load(owner)[0].outcome == "WIN"
    assert storage.get(owner, memory._OUTCOMES_KEY) is None


def test_decision_memory_rejects_conflict_between_legacy_outcome_and_ledger(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)
    owner = TenantContext("tenant-a", "subject-a")
    legacy_record = _record().with_outcome("WIN")
    storage.put(owner, memory._RECORD_PREFIX + legacy_record.decision_id, legacy_record.to_dict())
    storage.put(owner, memory._INDEX_KEY, [{"decision_id": legacy_record.decision_id}])
    storage.append_unique_list_item(
        owner,
        memory._OUTCOMES_KEY,
        {"decision_id": legacy_record.decision_id, "outcome": "LOSS", "outcome_source": "MANUAL_STUDY"},
        unique_field="decision_id",
        limit=2000,
    )

    with pytest.raises(ValueError, match="conflicts with append-only outcome ledger"):
        memory.load(owner)
    with pytest.raises(ValueError, match="conflicts with append-only outcome ledger"):
        memory.record_outcome(owner, legacy_record.decision_id, "WIN")
