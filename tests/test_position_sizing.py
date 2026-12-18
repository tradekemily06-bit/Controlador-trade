from __future__ import annotations

import unittest

from analysis.position_sizing import (
    InstrumentRiskSpecification,
    calculate_research_position_size,
)


class PositionSizingTests(unittest.TestCase):
    def setUp(self):
        self.spec = InstrumentRiskSpecification(
            symbol="EURUSD",
            tick_size=0.0001,
            tick_value_per_lot_account_currency=10.0,
            minimum_quantity=0.01,
            maximum_quantity=100.0,
            quantity_step=0.01,
            margin_required_per_lot_account_currency=1000.0,
            account_currency="USD",
            source_id="broker-instrument-metadata",
            observed_at="2026-11-28T12:00:00Z",
        )
        self.kwargs = dict(
            specification=self.spec,
            account_equity=10000.0,
            risk_percent=1.0,
            entry_price=1.1000,
            stop_price=1.0950,
            available_margin=10000.0,
            round_trip_cost_per_lot_account_currency=2.0,
            cost_source_id="broker-cost-schedule",
            cost_observed_at="2026-11-28T12:00:00Z",
            adverse_slippage_ticks=2.0,
            gap_buffer_ticks=3.0,
            # Explicit zero is valid only for isolated research fixtures.
            existing_open_risk_account_currency=0.0,
        )

    def test_sizes_down_using_risk_margin_and_buffers(self):
        result = calculate_research_position_size(**self.kwargs)
        self.assertEqual(result["status"], "RESEARCH_SIZE_AVAILABLE")
        self.assertAlmostEqual(result["loss_per_quantity_unit"], 552.0)
        self.assertAlmostEqual(result["quantity"], 0.18)
        self.assertLessEqual(result["estimated_loss_at_buffered_stop"], result["risk_budget"])
        self.assertFalse(result["execution_authorized"])

    def test_unknown_existing_open_risk_is_rejected(self):
        kwargs = dict(self.kwargs)
        kwargs.pop("existing_open_risk_account_currency")
        with self.assertRaisesRegex(ValueError, "unknown open-position risk"):
            calculate_research_position_size(**kwargs)

    def test_missing_cost_provenance_rejected(self):
        with self.assertRaisesRegex(ValueError, "cost_source_id"):
            calculate_research_position_size(**{**self.kwargs, "cost_source_id": ""})

    def test_naive_timestamp_rejected(self):
        with self.assertRaisesRegex(ValueError, "include a timezone"):
            calculate_research_position_size(**{
                **self.kwargs, "cost_observed_at": "2026-11-28T12:00:00"
            })

    def test_unknown_or_invalid_contract_spec_rejected(self):
        with self.assertRaisesRegex(ValueError, "tick_value"):
            bad = InstrumentRiskSpecification(**{
                **self.spec.__dict__, "tick_value_per_lot_account_currency": 0
            })
            calculate_research_position_size(**{**self.kwargs, "specification": bad})

    def test_portfolio_risk_cap_blocks_new_size(self):
        result = calculate_research_position_size(**{
            **self.kwargs, "existing_open_risk_account_currency": 100.0,
            "portfolio_risk_cap_percent": 1.0,
        })
        self.assertEqual(result["quantity"], 0.0)
        self.assertEqual(result["status"], "BLOCKED_BELOW_MINIMUM_QUANTITY")

    def test_margin_limits_quantity(self):
        result = calculate_research_position_size(**{**self.kwargs, "available_margin": 5.0})
        self.assertEqual(result["quantity"], 0.0)
        self.assertEqual(result["status"], "BLOCKED_BELOW_MINIMUM_QUANTITY")

    def test_never_rounds_quantity_up(self):
        result = calculate_research_position_size(**{
            **self.kwargs, "risk_percent": 0.1
        })
        self.assertLessEqual(result["estimated_loss_at_buffered_stop"], result["risk_budget"])


if __name__ == "__main__":
    unittest.main()
