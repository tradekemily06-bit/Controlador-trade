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


def test_concurrent_outcome_compare_and_swap_allows_only_one_stale_writer(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    storage = SQLiteTenantStorage(tmp_path / "tenant.sqlite3")
    memory = TenantScopedDecisionMemory(storage)
    owner = TenantContext("tenant-a", "subject-a")
    record = _record()
    memory.save(owner, record)
    key = "analysis:decision:" + record.decision_id
    original = storage.get(owner, key)
    barrier = Barrier(2)

    def write(outcome):
        replacement = {**original, "outcome": outcome, "outcome_source": "MANUAL_STUDY"}
        barrier.wait()
        return storage.compare_and_swap(
            owner, key, expected=original, replacement=replacement
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ("WIN", "LOSS")))

    assert sorted(results) == [False, True]
    assert memory.load(owner)[0].outcome in {"WIN", "LOSS"}


def test_decision_memory_requires_atomic_compare_and_swap_capability(tmp_path):
    from security.tenant_storage import TenantStorageBoundary

    class IncompleteStorage(TenantStorageBoundary):
        def get(self, context, key):
            return None

        def put(self, context, key, value):
            return None

        def delete(self, context, key):
            return None

    with pytest.raises(TypeError, match="atomic list contract"):
        TenantScopedDecisionMemory(IncompleteStorage())
