"""Regression tests for the fail-closed paper risk pipeline."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paper_trading
from risk_engine import evaluate
from trade_readiness import build_trade_plan


def ready_plan(symbol="BTC", price=100.0):
    return {
        "symbol": symbol, "state": "PAPER_READY", "price_usd": price,
        "wallet_exit_pressure": 10,
        "risk": {
            "max_account_risk_pct": 1.0, "stop_loss_pct": 3.0,
            "take_profit_pct": 6.0, "take_profit_1_pct": 6.0,
            "take_profit_2_pct": 6.0, "leverage_cap": 4,
        },
    }


class PaperTradingRiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "paper_trades.json"
        self.path_patch = patch.object(paper_trading, "STATE_FILE", self.state_path)
        self.path_patch.start()

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_readiness_risk_profile(self):
        candidate = {
            "symbol": "BTC", "price_usd": 100, "wallet_conviction_score": 15,
            "wallet_unique_active_count": 1, "vol_changes": {"1d": 2},
            "current_volume": 1000, "quote": {"market_cap": 10000},
        }
        risk = build_trade_plan(candidate)["risk"]
        self.assertEqual(risk["max_account_risk_pct"], 1.0)
        self.assertEqual(risk["stop_loss_pct"], 3.0)
        self.assertEqual(risk["take_profit_pct"], 6.0)
        self.assertEqual(risk["leverage_cap"], 4)

    def test_risk_gate_rejects_bad_leverage_and_stop(self):
        plan = ready_plan()
        plan["risk"]["leverage_cap"] = 5
        self.assertIn("leverage_cap_out_of_bounds", evaluate(plan)["blockers"])
        plan = ready_plan()
        plan["risk"]["stop_loss_pct"] = 4
        self.assertIn("stop_loss_out_of_bounds", evaluate(plan)["blockers"])

    def test_disabled_update_does_not_create_state(self):
        result = paper_trading.update([ready_plan()], enabled=False)
        self.assertTrue(result["disabled"])
        self.assertFalse(self.state_path.exists())

    def test_entry_size_and_entry_fee(self):
        state = paper_trading.update([ready_plan()], enabled=True)
        self.assertEqual(len(state["open"]), 1)
        position = state["open"][0]
        self.assertLess(position["notional_usd"], 100 / 3)
        self.assertGreater(position["notional_usd"], 32)
        self.assertAlmostEqual(position["initial_margin_usd"], position["notional_usd"] / 4, places=5)
        self.assertAlmostEqual(position["entry_fee_usd"], position["notional_usd"] * 0.0005, places=7)
        self.assertEqual(position["leverage"], 4)

    def test_take_profit_closes_and_charges_both_sides(self):
        paper_trading.update([ready_plan()], enabled=True)
        state = paper_trading.update([ready_plan(price=106)], enabled=True)
        self.assertEqual(len(state["open"]), 0)
        closed = state["closed"][-1]
        self.assertEqual(closed["exit_reason"], "TAKE_PROFIT_2")
        self.assertGreater(closed["gross_pnl_usd"], 0)
        self.assertGreater(closed["exit_fee_usd"], 0)
        self.assertAlmostEqual(closed["net_pnl_usd"], closed["gross_pnl_usd"] - closed["entry_fee_usd"] - closed["exit_fee_usd"], places=7)

    def test_stop_loss_closes(self):
        paper_trading.update([ready_plan()], enabled=True)
        state = paper_trading.update([ready_plan(price=97)], enabled=True)
        self.assertEqual(len(state["open"]), 0)
        self.assertEqual(state["closed"][-1]["exit_reason"], "STOP_LOSS")

    def test_open_position_cap_is_ten(self):
        plans = [ready_plan("C" + str(i)) for i in range(12)]
        state = paper_trading.update(plans, enabled=True)
        self.assertEqual(len(state["open"]), 10)

    def test_daily_loss_limit_blocks_new_entries_after_three_stops(self):
        opening = [ready_plan("L" + str(i)) for i in range(3)]
        paper_trading.update(opening, enabled=True)
        losing = [ready_plan("L" + str(i), price=97) for i in range(3)]
        losing.append(ready_plan("NEXT"))
        state = paper_trading.update(losing, enabled=True)
        self.assertEqual(len(state["closed"]), 3)
        self.assertLessEqual(state["summary"]["account"]["daily_pnl_usd"], -3.0)
        self.assertEqual(len(state["open"]), 0)

    def test_corrupt_state_is_never_overwritten(self):
        self.state_path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            paper_trading.update([ready_plan()], enabled=True)
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "{bad json")


if __name__ == "__main__":
    unittest.main()
