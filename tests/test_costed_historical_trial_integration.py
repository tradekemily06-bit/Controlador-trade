from __future__ import annotations

from datetime import datetime, timedelta, timezone

from analysis.historical_trial_evaluator import evaluate_and_record_trial
from analysis.position_sizing import InstrumentRiskSpecification
from analysis.tenant_strategy_trial_ledger import TenantStrategyTrialLedger
from core.models import Signal
from security.tenant_context import TenantContext


def test_costed_historical_trial_persists_net_metrics_in_tenant_ledger(tmp_path):
    ledger = TenantStrategyTrialLedger(tmp_path / "trials.sqlite3")
    owner = TenantContext("tenant-costed", "subject-costed")
    start = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    candles = [
        {"timestamp": start.isoformat(), "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1, "volume": 100},
        {"timestamp": (start + timedelta(minutes=1)).isoformat(), "open": 1.1, "high": 1.101, "low": 1.0999, "close": 1.1008, "volume": 110},
        {"timestamp": (start + timedelta(minutes=2)).isoformat(), "open": 1.1008, "high": 1.101, "low": 1.1005, "close": 1.1007, "volume": 120},
    ]
    decisions = [
        {"decision": "EXECUTAR", "signal": Signal.COMPRA.value, "reason": "test entry"},
        {"decision": "AGUARDAR", "signal": Signal.AGUARDAR.value, "reason": "no entry"},
        {"decision": "AGUARDAR", "signal": Signal.AGUARDAR.value, "reason": "no entry"},
    ]
    spec = InstrumentRiskSpecification(
        symbol="EURUSD", tick_size=0.0001,
        tick_value_per_lot_account_currency=10.0,
        minimum_quantity=0.01, maximum_quantity=100.0, quantity_step=0.01,
        margin_required_per_lot_account_currency=1000.0,
        account_currency="USD", source_id="broker-contract",
        observed_at="2026-11-27T09:59:00Z",
    )
    result = evaluate_and_record_trial(
        ledger=ledger,
        tenant_context=owner,
        phase="SELECTION",
        experiment_id="costed-replay",
        trial_id="trial-1",
        strategy_version="manual-test-v1",
        dataset_id="ohlcv-1",
        candles_payload=candles,
        decisions_payload=decisions,
        take_profit_distance=0.0005,
        stop_loss_distance=0.0005,
        instrument_specification=spec.__dict__,
        trade_cost_inputs=[{
            "trade_index": 0,
            "quantity": 0.1,
            "capital_at_risk": 10.0,
            "costs": {
                "spread": 1.0, "commission": 2.0, "slippage": 0.5,
                "swap": 0.0, "financing": 0.0, "conversion": 0.0,
                "currency": "USD", "source_id": "broker-costs",
                "verified_at": "2026-11-27T09:59:00Z",
            },
        }],
    )

    assert result["costed_trade_metrics"]["costed_trade_count"] == 1
    assert result["metrics"]["cost_status"] == "COMPLETE_COST_INPUTS_CALLER_ATTESTED"
    assert abs(result["metrics"]["net_total_profit_account_currency"] - 4.65) < 1e-9
    assert result["execution_authorized"] is False
    stored = ledger.list_experiment(owner, "costed-replay")
    assert abs(stored[0]["metrics"]["net_total_profit_account_currency"] - 4.65) < 1e-9
