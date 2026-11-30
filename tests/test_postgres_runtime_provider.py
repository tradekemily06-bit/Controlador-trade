from __future__ import annotations

import pytest

from integration.postgres_runtime_provider import PostgresConnectionFactory


def test_postgres_provider_is_not_selected_without_a_dsn(monkeypatch):
    monkeypatch.delenv("CONTROLADOR_POSTGRES_DSN", raising=False)
    assert PostgresConnectionFactory.from_environment() is None


def test_postgres_provider_requires_explicit_operator_acknowledgements(monkeypatch):
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://runtime-user:secret@db.example.test/controlador?sslmode=require",
    )
    monkeypatch.delenv("CONTROLADOR_POSTGRES_SHARED_DATABASE_ACK", raising=False)
    monkeypatch.delenv("CONTROLADOR_POSTGRES_DURABILITY_ACK", raising=False)
    with pytest.raises(RuntimeError, match="SHARED_DATABASE_ACK"):
        PostgresConnectionFactory.from_environment()

    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE_ACK", "true")
    with pytest.raises(RuntimeError, match="DURABILITY_ACK"):
        PostgresConnectionFactory.from_environment()


def test_postgres_provider_requires_tls_for_non_local_hosts():
    with pytest.raises(ValueError, match="explicitly require TLS"):
        PostgresConnectionFactory(
            "postgresql://runtime-user:secret@db.example.test/controlador",
            shared_database_acknowledged=True,
            durability_acknowledged=True,
        )


def test_postgres_provider_only_allows_insecure_mode_for_explicit_local_development():
    with pytest.raises(ValueError, match="explicitly require TLS"):
        PostgresConnectionFactory(
            "postgresql://runtime-user:secret@db.example.test/controlador?sslmode=disable",
            shared_database_acknowledged=True,
            durability_acknowledged=True,
            allow_insecure_local=True,
        )
    local = PostgresConnectionFactory(
        "postgresql://runtime-user:secret@127.0.0.1/controlador?sslmode=disable",
        shared_database_acknowledged=True,
        durability_acknowledged=True,
        allow_insecure_local=True,
    )
    assert local.shared_database is True
    assert local.production_durable is True


def test_postgres_provider_requires_secure_acknowledgements_and_redacts_dsn(monkeypatch):
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://runtime-user:secret@db.example.test/controlador?sslmode=verify-full",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE_ACK", "true")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_ACK", "true")
    provider = PostgresConnectionFactory.from_environment()
    assert provider is not None
    assert provider.shared_database is True
    assert provider.production_durable is True
    assert "secret" not in repr(provider)
    assert "UNVERIFIED" in repr(provider)


def test_postgres_provider_rejects_invalid_connection_timeout(monkeypatch):
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "postgresql://runtime-user:secret@db.example.test/controlador?sslmode=require",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE_ACK", "true")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DURABILITY_ACK", "true")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_CONNECT_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValueError, match="connect_timeout"):
        PostgresConnectionFactory.from_environment()


def test_connection_factory_uses_psycopg3_without_exposing_dsn(monkeypatch):
    import sys
    from types import SimpleNamespace

    calls = []
    sentinel = object()
    fake_psycopg = SimpleNamespace(
        connect=lambda *args, **kwargs: calls.append((args, kwargs)) or sentinel
    )
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    dsn = "postgresql://runtime-user:secret@db.example.test/controlador?sslmode=verify-full"
    factory = PostgresConnectionFactory(
        dsn,
        connect_timeout=7,
        shared_database_acknowledged=True,
        durability_acknowledged=True,
    )
    assert factory() is sentinel
    assert calls == [(
        (dsn,),
        {
            "connect_timeout": 7,
            "application_name": "controlador-trade-standalone",
        },
    )]
    assert "secret" not in repr(factory)
