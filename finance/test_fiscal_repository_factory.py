from __future__ import annotations

import pytest

from finance.fiscal_repository_factory import build_fiscal_repositories


def test_unknown_fiscal_backend_fails_closed(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="sqlite ou postgresql"):
        build_fiscal_repositories("mysql", tmp_path / "fiscal.sqlite3")


def test_postgres_requires_host_injected_connection_factory(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="connection_factory"):
        build_fiscal_repositories("postgresql", tmp_path / "fiscal.sqlite3")
    assert not (tmp_path / "fiscal.sqlite3").exists()


def test_sqlite_backend_rejects_unused_postgres_factory(tmp_path) -> None:
    def connection_factory():
        raise AssertionError("não deve ser chamada")

    with pytest.raises(RuntimeError, match="não pode ser fornecida"):
        build_fiscal_repositories(
            "sqlite", tmp_path / "fiscal.sqlite3",
            connection_factory=connection_factory,
        )
    assert not (tmp_path / "fiscal.sqlite3").exists()


def test_sqlite_backend_remains_explicit_default(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "fiscal-factory-test")
    database = tmp_path / "fiscal.sqlite3"
    repositories = build_fiscal_repositories("sqlite", database)

    assert repositories.backend == "sqlite"
    assert repositories.owner_id.startswith("single:")
    assert database.exists()
    assert repositories.reserve.settings(repositories.owner_id)["BR_DAY_TRADE"] == 20.0
