from __future__ import annotations

import pytest

from integration.standalone_runtime import StandaloneRuntime


@pytest.mark.parametrize(
    "flag",
    [
        "CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED",
        "CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED",
        "CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED",
        "CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED",
        "CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED",
        "CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED",
        "CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED",
        "CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED",
        "CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED",
        "CONTROLADOR_ASSISTANT_CONVERSATIONS_POSTGRES_ENABLED",
        "CONTROLADOR_TENANT_NOTIFICATION_OUTBOX_POSTGRES_ENABLED",
    ],
)
def test_environment_postgres_flags_fail_closed_before_runtime_creation(
    flag, monkeypatch, tmp_path
):
    """No partial PostgreSQL flag may silently leave the remaining runtime on SQLite."""
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "runtime-test-owner")
    monkeypatch.setenv(
        "CONTROLADOR_POSTGRES_DSN",
        "host=db.example dbname=controlador user=app sslmode=verify-full",
    )
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    monkeypatch.setenv("CONTROLADOR_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv(flag, "1")

    with pytest.raises(RuntimeError, match="production durability attestation"):
        StandaloneRuntime.from_environment()

    # The failure occurs while validating the shared adapter, before any
    # SQLite runtime directory or worker can be created.
    assert not (tmp_path / "runtime").exists()
