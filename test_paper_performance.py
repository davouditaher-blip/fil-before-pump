"""Tests for account-aware paper performance reporting."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paper_performance as pp


class TestPaperPerformance(unittest.TestCase):
    def test_legacy_percentage_trades_are_separated_from_account_metrics(self):
        state = {
            "mode": "PAPER_ONLY",
            "orders_enabled": False,
            "open": [],
            "closed": [
                {"id": "old-win", "pnl_pct": 12.0, "wallet_proven": 1},
                {"id": "old-loss", "pnl_pct": -5.0, "wallet_shared": 1},
            ],
            "summary": {"closed_count": 2},
        }
        report = pp.build(state, write=False)
        self.assertEqual(report["accounted_closed_trades"], 0)
        self.assertIsNone(report["win_rate_pct"])
        self.assertEqual(report["account"]["status"], "NOT_INITIALIZED")
        self.assertEqual(report["legacy_diagnostic_only"]["wins"], 1)
        self.assertEqual(report["legacy_diagnostic_only"]["losses"], 1)
        self.assertEqual(report["legacy_diagnostic_only"]["win_rate_pct"], 50.0)
        self.assertEqual(report["wallet_evidence"]["proven_entry_trades"], 0)
        self.assertEqual(
            report["legacy_diagnostic_only"]["status"],
            "NOT_ACCOUNTED_NOT_USED_FOR_ACCOUNT_PROFITABILITY",
        )

    def test_accounted_trades_use_net_usd_after_both_fees(self):
        state = {
            "mode": "PAPER_ONLY",
            "orders_enabled": False,
            "account": {
                "initial_equity_usd": 100.0,
                "realized_pnl_usd": 1.50,
                "daily_pnl_usd": 1.50,
                "daily_loss_limit_usd": 3.0,
                "used_margin_usd": 12.0,
                "available_margin_usd": 89.5,
            },
            "summary": {"account": {
                "equity_usd": 101.5,
                "unrealized_net_pnl_usd": 0.0,
                "daily_loss_blocked": False,
                "used_margin_usd": 12.0,
                "available_margin_usd": 89.5,
            }},
            "open": [],
            "closed": [
                {
                    "id": "win", "accounting_status": "ACCOUNTED",
                    "net_pnl_usd": 3.0, "gross_pnl_usd": 3.2,
                    "entry_fee_usd": 0.1, "exit_fee_usd": 0.1,
                    "exit_time": "2026-12-01T10:00:00+00:00",
                    "wallet_proven": 1, "wallet_shared": 1,
                    "wallet_conviction_score": 20,
                },
                {
                    "id": "loss", "accounting_status": "ACCOUNTED",
                    "net_pnl_usd": -1.5, "gross_pnl_usd": -1.3,
                    "entry_fee_usd": 0.1, "exit_fee_usd": 0.1,
                    "exit_time": "2026-12-01T11:00:00+00:00",
                },
                {"id": "legacy", "pnl_pct": 25.0},
            ],
        }
        report = pp.build(state, write=False)
        self.assertEqual(report["closed_trades"], 3)
        self.assertEqual(report["accounted_closed_trades"], 2)
        self.assertEqual(report["legacy_closed_trades"], 1)
        self.assertEqual(report["wins"], 1)
        self.assertEqual(report["losses"], 1)
        self.assertEqual(report["win_rate_pct"], 50.0)
        self.assertEqual(report["net_pnl_usd"], 1.5)
        self.assertEqual(report["fees_paid_closed_usd"], 0.4)
        self.assertEqual(report["profit_factor"], 2.0)
        self.assertEqual(report["expectancy_net_usd_per_trade"], 0.75)
        self.assertEqual(report["account_return_pct"], 1.5)
        self.assertEqual(report["account"]["daily_loss_blocked"], False)
        self.assertEqual(report["wallet_evidence"]["proven_entry_trades"], 1)
        self.assertEqual(report["legacy_diagnostic_only"]["wins"], 1)

    def test_drawdown_uses_chronological_net_account_pnl(self):
        trades = [
            {"net_pnl_usd": -4.0, "exit_time": "2026-12-01T02:00:00Z"},
            {"net_pnl_usd": 10.0, "exit_time": "2026-12-01T01:00:00Z"},
        ]
        self.assertAlmostEqual(pp._max_drawdown(100.0, trades), 3.6364, places=3)

    def test_invalid_or_execution_enabled_state_is_rejected(self):
        with self.assertRaises(ValueError):
            pp.build({"mode": "LIVE", "orders_enabled": True}, write=False)
        with self.assertRaises(ValueError):
            pp.build({"mode": "PAPER_ONLY", "orders_enabled": False, "closed": "not-a-list"}, write=False)

    def test_report_write_is_atomic_and_does_not_mutate_source_state(self):
        state = {
            "mode": "PAPER_ONLY", "orders_enabled": False,
            "open": [], "closed": [],
            "account": {"initial_equity_usd": 100.0, "realized_pnl_usd": 0.0},
        }
        before = copy.deepcopy(state)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "paper_performance.json"
            with patch.object(pp, "OUT", output):
                report = pp.build(state, write=True)
            self.assertTrue(output.exists())
            self.assertFalse(output.with_name(output.name + ".tmp").exists())
            self.assertEqual(report["sample_status"], "INSUFFICIENT_SAMPLE")
            self.assertEqual(state, before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
