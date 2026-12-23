import sqlite3

import pytest

from analysis.decision_record import DecisionRecord
from analysis.decision_store import DecisionStore


def make_record(decision_id: str = "d-1", outcome: str | None = None) -> DecisionRecord:
    return DecisionRecord(
        decision_id=decision_id,
        created_at="2026-09-11T12:00:00+00:00",
        symbol="EURUSD",
        timeframe="M5",
        signal="COMPRA",
        score=91.0,
        confirmed=True,
        reason="Confirmação de teste.",
        execution_allowed=False,
        outcome=outcome,
    )


def test_decision_store_persists_and_loads(tmp_path):
    database = tmp_path / "decisions.sqlite3"
    first = DecisionStore(str(database))
    first.save(make_record())

    second = DecisionStore(str(database))
    loaded = second.load()

    assert len(loaded) == 1
    assert loaded[0] == make_record()


def test_decision_store_updates_outcome_without_duplicate(tmp_path):
    database = tmp_path / "decisions.sqlite3"
    store = DecisionStore(str(database))
    store.save(make_record())
    store.save(make_record(outcome="WIN"))

    loaded = store.load()
    assert len(loaded) == 1
    assert loaded[0].outcome == "WIN"


def test_decision_store_is_optional_and_in_memory_compatible(monkeypatch):
    monkeypatch.delenv("CONTROLADOR_DECISION_DB", raising=False)
    monkeypatch.delenv("CONTROLADOR_DECISION_STORE_FAIL_CLOSED", raising=False)
    store = DecisionStore()
    assert store.database_path is None
    assert store.load() == []


def test_decision_store_failure_is_fail_soft(tmp_path):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("blocked", encoding="utf-8")
    store = DecisionStore(str(blocked / "decisions.sqlite3"))

    assert store.database_path is None
    store.save(make_record())
    assert store.load() == []


def test_fail_closed_requires_configured_database(monkeypatch):
    monkeypatch.delenv("CONTROLADOR_DECISION_DB", raising=False)
    with pytest.raises(RuntimeError, match="exige CONTROLADOR_DECISION_DB"):
        DecisionStore(fail_on_error=True)


def test_fail_closed_surfaces_initialization_failure(tmp_path):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("blocked", encoding="utf-8")
    with pytest.raises(RuntimeError, match="inicialização"):
        DecisionStore(str(blocked / "decisions.sqlite3"), fail_on_error=True)


@pytest.mark.parametrize("operation", ["save", "load"])
def test_fail_closed_surfaces_runtime_storage_failure(tmp_path, monkeypatch, operation):
    store = DecisionStore(str(tmp_path / "decisions.sqlite3"), fail_on_error=True)

    def fail_connect():
        raise sqlite3.OperationalError("simulated storage failure")

    monkeypatch.setattr(store, "_connect", fail_connect)
    with pytest.raises(RuntimeError, match="persistência"):
        if operation == "save":
            store.save(make_record())
        else:
            store.load()


def test_fail_closed_environment_flag_is_honored(monkeypatch):
    monkeypatch.delenv("CONTROLADOR_DECISION_DB", raising=False)
    monkeypatch.setenv("CONTROLADOR_DECISION_STORE_FAIL_CLOSED", "1")

    with pytest.raises(RuntimeError, match="exige CONTROLADOR_DECISION_DB"):
        DecisionStore()
