from __future__ import annotations

import pytest

from analysis.tenant_forecast_audit_store import TenantForecastAuditStore
from security.tenant_context import TenantContext


def test_forecast_must_be_recorded_before_outcome_and_is_tenant_scoped(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-audit.sqlite3")
    alice = TenantContext("tenant-a", "alice")
    bob = TenantContext("tenant-a", "bob")
    other_tenant = TenantContext("tenant-b", "alice")

    recorded = store.record_forecast(
        alice,
        forecast_id="forecast-1",
        symbol="eurusd",
        timeframe="M1",
        direction="COMPRA",
        model_version="model-v1",
        probability=0.72,
        forecast_at="2026-11-27T10:00:00+00:00",
    )
    assert recorded["timeframe"] == "1m"
    assert recorded["calibration_status"] == "PENDING_OUTCOME"
    assert store.calibration_records(alice) == []
    assert store.calibration_records(bob) == []
    assert store.calibration_records(other_tenant) == []

    resolved = store.resolve_forecast(
        alice,
        "forecast-1",
        outcome=True,
        resolved_at="2026-11-27T10:01:00+00:00",
        provenance="REAL_MARKET_DATA",
    )
    assert resolved["resolved"] is True
    # Merely recording a forecast and a later outcome does not prove it was
    # generated out-of-sample; never promote it into calibration evidence.
    assert store.calibration_records(alice) == []
    assert store.calibration_forecasts(alice) == []



def test_forecast_store_does_not_assume_out_of_sample_status(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-oos-default.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    store.record_forecast(
        owner, forecast_id="not-proven-oos", symbol="EURUSD", timeframe="M1",
        direction="COMPRA", model_version="model-v1", probability=0.7,
        forecast_at="2026-11-27T10:00:00Z",
    )
    store.resolve_forecast(
        owner, "not-proven-oos", outcome=True,
        resolved_at="2026-11-27T10:01:00Z", provenance="REAL_MARKET_DATA",
    )
    assert store.calibration_records(owner) == []
    assert store.calibration_forecasts(owner) == []



def test_forecast_outcome_cannot_be_resolved_from_manual_or_simulated_labels(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-audit.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    store.record_forecast(
        owner, forecast_id="forecast-2", symbol="EURUSD", timeframe="M5",
        direction="VENDA", model_version="model-v1", probability=0.4,
        forecast_at="2026-11-27T10:00:00Z",
    )
    with pytest.raises(ValueError):
        store.resolve_forecast(
            owner, "forecast-2", outcome=False,
            resolved_at="2026-11-27T10:05:00Z", provenance="SIMULATED_DEMO",
        )
    with pytest.raises(ValueError):
        store.resolve_forecast(
            owner, "forecast-2", outcome=False,
            resolved_at="2026-11-27T10:05:00Z", provenance="MANUAL_STUDY",
        )
    assert store.calibration_records(owner) == []


def test_forecast_timestamp_must_precede_resolution_and_resolution_is_immutable(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-audit.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    store.record_forecast(
        owner, forecast_id="forecast-3", symbol="EURUSD", timeframe="M5",
        direction="COMPRA", model_version="model-v1", probability=0.6,
        forecast_at="2026-11-27T10:00:00Z",
    )
    with pytest.raises(ValueError):
        store.resolve_forecast(
            owner, "forecast-3", outcome=True,
            resolved_at="2026-11-27T09:59:00Z", provenance="REAL_MARKET_DATA",
        )
    store.resolve_forecast(
        owner, "forecast-3", outcome=True,
        resolved_at="2026-11-27T10:05:00Z", provenance="REAL_MARKET_DATA",
    )
    with pytest.raises(ValueError):
        store.resolve_forecast(
            owner, "forecast-3", outcome=False,
            resolved_at="2026-11-27T10:06:00Z", provenance="REAL_MARKET_DATA",
        )


def test_probability_store_rejects_non_finite_and_unrepresentable_values(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-probability-bounds.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    for index, probability in enumerate((float("nan"), float("inf"), float("-inf"), 10**1000)):
        with pytest.raises(ValueError):
            store.record_forecast(
                owner, forecast_id=f"invalid-{index}", symbol="EURUSD", timeframe="M1",
                direction="COMPRA", model_version="model-v1", probability=probability,
                forecast_at="2026-11-27T10:00:00Z",
            )
    assert store.calibration_records(owner) == []


def test_forecast_store_rejects_tampered_noncanonical_tenant_context(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-identity-tamper.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    object.__setattr__(owner, "tenant_id", " tenant-a ")
    with pytest.raises(PermissionError):
        store.calibration_records(owner)

    owner = TenantContext("tenant-a", "alice")
    object.__setattr__(owner, "subject_id", "alice" + chr(10))
    with pytest.raises(PermissionError):
        store.calibration_records(owner)


def test_invalid_probability_timeframe_and_identity_are_rejected(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-audit.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    with pytest.raises(ValueError):
        store.record_forecast(
            owner, forecast_id="bad-p", symbol="EURUSD", timeframe="M1",
            direction="COMPRA", model_version="model-v1", probability=1.2,
            forecast_at="2026-11-27T10:00:00Z",
        )
    with pytest.raises(ValueError):
        store.record_forecast(
            owner, forecast_id="bad-tf", symbol="EURUSD", timeframe="M60",
            direction="COMPRA", model_version="model-v1", probability=0.5,
            forecast_at="2026-11-27T10:00:00Z",
        )
    with pytest.raises(PermissionError):
        store.calibration_records({"tenant_id": "tenant-a", "subject_id": "alice"})


def test_explicit_out_of_sample_attestation_is_persisted_and_calibration_eligible(tmp_path):
    store = TenantForecastAuditStore(tmp_path / "forecast-oos-explicit.sqlite3")
    owner = TenantContext("tenant-a", "alice")
    recorded = store.record_forecast(
        owner, forecast_id="oos-forecast", symbol="EURUSD", timeframe="M5",
        direction="COMPRA", model_version="model-v2", probability=0.65,
        forecast_at="2026-11-27T10:00:00Z", out_of_sample=True,
    )
    assert recorded["out_of_sample_attested"] is True
    assert recorded["calibration_eligibility"] == "CALLER_ATTESTED_OOS_PENDING_OUTCOME"
    store.resolve_forecast(
        owner, "oos-forecast", outcome=True,
        resolved_at="2026-11-27T10:05:00Z", provenance="REAL_MARKET_DATA",
    )
    rows = store.calibration_records(owner)
    assert len(rows) == 1
    assert rows[0]["out_of_sample"] is True
    assert rows[0]["forecast_id"] == "oos-forecast"


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false"])
def test_out_of_sample_attestation_requires_a_real_boolean(tmp_path, value):
    store = TenantForecastAuditStore(tmp_path / "forecast-oos-type.sqlite3")
    with pytest.raises(ValueError, match="out_of_sample must be boolean"):
        store.record_forecast(
            TenantContext("tenant-a", "alice"), forecast_id="bad-oos",
            symbol="EURUSD", timeframe="M1", direction="COMPRA",
            model_version="model-v1", probability=0.5,
            forecast_at="2026-11-27T10:00:00Z", out_of_sample=value,
        )


def test_forecast_audit_rows_are_immutable_except_for_single_resolution(tmp_path):
    import sqlite3

    database = tmp_path / "forecast-immutable.sqlite3"
    store = TenantForecastAuditStore(database)
    owner = TenantContext("tenant-a", "alice")
    store.record_forecast(
        owner, forecast_id="immutable-forecast", symbol="EURUSD", timeframe="M1",
        direction="COMPRA", model_version="model-v1", probability=0.5,
        forecast_at="2026-11-27T10:00:00Z", out_of_sample=True,
    )
    with sqlite3.connect(database) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE tenant_probability_forecasts SET probability=0.99 "
                "WHERE forecast_id='immutable-forecast'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "DELETE FROM tenant_probability_forecasts "
                "WHERE forecast_id='immutable-forecast'"
            )
    # Direct SQL cannot bypass the chronology/provenance checks of the API.
    with sqlite3.connect(database) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE tenant_probability_forecasts "
                "SET resolved_at='2026-11-27T09:00:00Z', outcome=1, "
                "provenance='REAL_MARKET_DATA' WHERE forecast_id='immutable-forecast'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE tenant_probability_forecasts "
                "SET resolved_at='2026-11-27T10:05:00Z', outcome=1, "
                "provenance='MANUAL_STUDY' WHERE forecast_id='immutable-forecast'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE tenant_probability_forecasts "
                "SET resolved_at='2026-11-27T10:05:00Z', outcome=NULL, "
                "provenance='REAL_MARKET_DATA' WHERE forecast_id='immutable-forecast'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE tenant_probability_forecasts "
                "SET resolved_at='2026-11-27T10:05:00Z', outcome=1, "
                "provenance=NULL WHERE forecast_id='immutable-forecast'"
            )
    store.resolve_forecast(
        owner, "immutable-forecast", outcome=True,
        resolved_at="2026-11-27T10:05:00Z", provenance="REAL_MARKET_DATA",
    )
    with sqlite3.connect(database) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute(
                "UPDATE tenant_probability_forecasts SET outcome=0 "
                "WHERE forecast_id='immutable-forecast'"
            )
