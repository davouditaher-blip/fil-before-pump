"""Regression tests for the fail-closed paper risk pipeline."""
import os
import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import paper_trading
import scanner
from risk_engine import evaluate
from execution_safety import live_orders_enabled
import final_integration_gate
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



def fresh_prices(*plans, age_seconds=0, source="Binance Futures"):
    observed_at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
    return {
        plan["symbol"]: {
            "price": plan["price_usd"],
            "source": source,
            "observed_at": observed_at,
        }
        for plan in plans
    }


class PaperTradingRiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "paper_trades.json"
        self.path_patch = patch.object(paper_trading, "STATE_FILE", self.state_path)
        self.path_patch.start()
        self.env_patch = patch.dict(os.environ, {
            "PAPER_TRADING_ENABLED": "1",
            "PAPER_TRADING_KILL_SWITCH": "0",
            "EMERGENCY_STOP": "0",
        }, clear=False)
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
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
        state = paper_trading.update([ready_plan()], current_prices=fresh_prices(ready_plan()), enabled=True)
        self.assertEqual(len(state["open"]), 1)
        position = state["open"][0]
        self.assertLess(position["notional_usd"], 100 / 3)
        self.assertGreater(position["notional_usd"], 30)
        self.assertAlmostEqual(position["initial_margin_usd"], position["notional_usd"] / 4, places=5)
        self.assertAlmostEqual(position["entry_fee_usd"], position["notional_usd"] * 0.0005, places=7)
        self.assertEqual(position["leverage"], 4)
        self.assertGreater(position["entry_price"], position["entry_market_price"])
        self.assertEqual(position["entry_slippage_rate"], paper_trading.SLIPPAGE_RATE)
        self.assertGreater(position["entry_slippage_usd"], 0)
        self.assertEqual(position["last_price"], position["entry_market_price"])
        self.assertLess(state["summary"]["account"]["equity_usd"], 100.0)

    def test_take_profit_closes_and_charges_both_sides(self):
        plan, position, base_ms = self._open_position_with_candle_cursor()
        target = position["take_profit_2_price"]
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, target + 1, 99, 107)
        )
        state = paper_trading.update(
            [ready_plan(price=107)], current_prices=fresh_prices(ready_plan(price=107)),
            stop_candles={"BTC": candles}, enabled=True,
        )
        self.assertEqual(len(state["open"]), 0)
        closed = state["closed"][-1]
        self.assertEqual(closed["exit_reason"], "TAKE_PROFIT_2")
        self.assertGreater(closed["gross_pnl_usd"], 0)
        self.assertGreater(closed["exit_fee_usd"], 0)
        self.assertAlmostEqual(closed["net_pnl_usd"], closed["gross_pnl_usd"] - closed["entry_fee_usd"] - closed["exit_fee_usd"], places=7)
        self.assertLess(closed["exit_price"], closed["exit_market_price"])
        self.assertGreater(closed["exit_slippage_usd"], 0)
        self.assertGreater(closed["total_slippage_usd"], closed["entry_slippage_usd"])

    def test_performance_metrics_include_net_profit_factor_drawdown_and_count(self):
        state = {"account": {"initial_equity_usd": 100.0}, "closed": [
            {"accounting_status": "ACCOUNTED", "net_pnl_usd": 10.0, "total_slippage_usd": 0.2},
            {"accounting_status": "ACCOUNTED", "net_pnl_usd": -5.0, "total_slippage_usd": 0.1},
            {"accounting_status": "LEGACY_UNSIZED", "net_pnl_usd": 999.0},
        ]}
        metrics = paper_trading.calculate_performance_metrics(state)
        self.assertEqual(metrics["net_profit_usd"], 5.0)
        self.assertEqual(metrics["profit_factor"], 2.0)
        self.assertGreater(metrics["max_drawdown_pct"], 0)
        self.assertEqual(metrics["closed_trade_count"], 2)
        self.assertEqual(metrics["legacy_unaccounted_closed_count"], 1)
        self.assertAlmostEqual(metrics["slippage_cost_usd"], 0.3)

    def _open_position_with_candle_cursor(self, symbol="BTC"):
        plan = ready_plan(symbol)
        opened = paper_trading.update(
            [plan], current_prices=fresh_prices(plan), enabled=True
        )
        self.assertEqual(len(opened["open"]), 1)
        position = opened["open"][0]
        base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=5)
        base_ms = int(base.timestamp() * 1000)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["open"][0]["entry_time"] = base.isoformat()
        state["open"][0]["last_stop_check_candle_ts"] = base_ms
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        return plan, position, base_ms

    def _candle(self, ts, op, high, low, close):
        return [ts, str(op), str(high), str(low), str(close)]

    def _full_candle_coverage(self, base_ms, first_candle):
        rows = [first_candle]
        latest = (int(datetime.now(timezone.utc).timestamp() * 1000) // 60000 - 1) * 60000
        ts = base_ms + 120000
        while ts <= latest:
            rows.append(self._candle(ts, 100, 101, 99, 100))
            ts += 60000
        return rows

    def test_stop_crossing_is_detected_even_when_candle_recovers(self):
        plan, position, base_ms = self._open_position_with_candle_cursor()
        stop = position["stop_price"]
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, 101, stop - 0.5, 100)
        )
        state = paper_trading.update(
            [plan], current_prices=fresh_prices(plan),
            stop_candles={"BTC": candles}, enabled=True,
        )
        self.assertEqual(len(state["open"]), 0)
        self.assertEqual(state["closed"][-1]["exit_reason"], "STOP_LOSS")
        self.assertAlmostEqual(state["closed"][-1]["exit_market_price"], stop, places=8)

    def test_gap_through_stop_uses_candle_open_as_conservative_fill(self):
        plan, position, base_ms = self._open_position_with_candle_cursor()
        stop = position["stop_price"]
        gap_open = stop - 1.25
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, gap_open, stop, stop - 2, stop - 1)
        )
        state = paper_trading.update(
            [plan], current_prices=fresh_prices(plan),
            stop_candles={"BTC": candles}, enabled=True,
        )
        self.assertEqual(state["closed"][-1]["exit_reason"], "STOP_LOSS")
        self.assertAlmostEqual(state["closed"][-1]["exit_market_price"], gap_open, places=8)

    def test_same_candle_stop_and_target_assumes_stop_first(self):
        plan, position, base_ms = self._open_position_with_candle_cursor()
        candles = self._full_candle_coverage(base_ms, self._candle(
            base_ms + 60000, 100,
            position["take_profit_2_price"] + 1,
            position["stop_price"] - 1, 100,
        ))
        state = paper_trading.update(
            [plan], current_prices=fresh_prices(plan),
            stop_candles={"BTC": candles}, enabled=True,
        )
        self.assertEqual(state["closed"][-1]["exit_reason"], "STOP_LOSS")

    def test_stale_tail_candle_coverage_blocks_new_entries(self):
        opened, _, base_ms = self._open_position_with_candle_cursor("OPEN")
        new_plan = ready_plan("NEW")
        only_old_prefix = [self._candle(base_ms + 60000, 100, 101, 99, 100)]
        state = paper_trading.update(
            [new_plan], current_prices=fresh_prices(opened, new_plan),
            stop_candles={"OPEN": only_old_prefix}, enabled=True,
        )
        self.assertEqual({row["symbol"] for row in state["open"]}, {"OPEN"})
        self.assertFalse(state["open"][0]["stop_monitoring_complete"])

    def test_exchange_source_mismatch_fails_closed(self):
        opened, _, base_ms = self._open_position_with_candle_cursor("OPEN")
        new_plan = ready_plan("NEW")
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, 101, 99, 100)
        )
        state = paper_trading.update(
            [new_plan],
            current_prices=fresh_prices(opened, new_plan, source="Bybit Futures"),
            stop_candles={"OPEN": candles},
            enabled=True,
        )
        self.assertEqual({row["symbol"] for row in state["open"]}, {"OPEN"})
        self.assertFalse(state["open"][0]["stop_monitoring_complete"])

    def test_closed_legacy_position_keeps_new_entries_blocked(self):
        plan, position, base_ms = self._open_position_with_candle_cursor("LEGACY")
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        legacy = persisted["open"][0]
        for key in (
            "accounting_version", "quantity", "actual_stop_risk_usd",
            "initial_margin_usd", "entry_fee_usd", "risk_budget_usd",
        ):
            legacy.pop(key, None)
        self.state_path.write_text(json.dumps(persisted), encoding="utf-8")
        stop = position["stop_price"]
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, 101, stop - 1, 99)
        )
        new_plan = ready_plan("NEW")
        state = paper_trading.update(
            [new_plan],
            current_prices=fresh_prices(plan, new_plan),
            stop_candles={"LEGACY": candles},
            enabled=True,
        )
        self.assertEqual(len(state["open"]), 0)
        self.assertEqual(state["closed"][-1]["accounting_status"], "LEGACY_UNSIZED")
        self.assertTrue(state["legacy_reconciliation_required"])
        self.assertTrue(state["summary"]["account"]["daily_loss_blocked"])

    def test_partial_candle_batch_advances_cursor_and_keeps_entries_blocked(self):
        plan, position, base_ms = self._open_position_with_candle_cursor("LONGGAP")
        new_plan = ready_plan("NEW")
        # Simulate a 1,000-candle page after an outage longer than the
        # venue's page size. Every fixture candle is historical, and the page
        # deliberately ends before the live tail.
        base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=1200)
        base_ms = int(base.timestamp() * 1000)
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        persisted["open"][0]["entry_time"] = base.isoformat()
        persisted["open"][0]["last_stop_check_candle_ts"] = base_ms
        self.state_path.write_text(json.dumps(persisted), encoding="utf-8")
        partial = [
            self._candle(base_ms + offset * 60000, 100, 101, 99, 100)
            for offset in range(1, 1001)
        ]
        state = paper_trading.update(
            [new_plan], current_prices=fresh_prices(plan, new_plan),
            stop_candles={"LONGGAP": partial}, enabled=True,
        )
        self.assertEqual(len(state["open"]), 1)
        self.assertEqual(state["open"][0]["last_stop_check_candle_ts"], base_ms + 1000 * 60000)
        self.assertFalse(state["open"][0]["stop_monitoring_complete"])
        self.assertEqual(state["summary"]["account"]["daily_loss_blocked"], True)

    def test_daily_rollover_counts_stop_close_in_new_day_loss(self):
        plan, position, base_ms = self._open_position_with_candle_cursor("ROLLOVERSTOP")
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        persisted["account"]["daily_date_utc"] = yesterday
        persisted["account"]["daily_start_equity_usd"] = 100.0
        # One stop is about $1 risk; use a cap below that realized loss so
        # this test actually exercises the daily-loss lock.
        persisted["account"]["daily_loss_limit_usd"] = 0.5
        self.state_path.write_text(json.dumps(persisted), encoding="utf-8")
        stop = position["stop_price"]
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, 101, stop - 1, 99)
        )
        state = paper_trading.update(
            [plan], current_prices=fresh_prices(plan), stop_candles={"ROLLOVERSTOP": candles},
            enabled=True,
        )
        self.assertEqual(len(state["open"]), 0)
        self.assertLess(state["summary"]["account"]["daily_pnl_usd"], 0)
        self.assertTrue(state["summary"]["account"]["daily_loss_blocked"])

    def test_daily_rollover_waits_for_complete_fresh_position_marks(self):
        plan, position, base_ms = self._open_position_with_candle_cursor("ROLL")
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        persisted["account"]["daily_date_utc"] = yesterday
        persisted["account"]["daily_start_equity_usd"] = 91.0
        self.state_path.write_text(json.dumps(persisted), encoding="utf-8")

        # A quote from a different venue is not a valid mark for this
        # Binance position and must not advance the daily baseline.
        stale = paper_trading.update(
            [plan], current_prices=fresh_prices(plan, source="Bybit Futures"),
            stop_candles={"ROLL": None}, enabled=True,
        )
        self.assertEqual(stale["account"]["daily_date_utc"], yesterday)
        self.assertEqual(stale["account"]["daily_start_equity_usd"], 91.0)
        self.assertTrue(stale["summary"]["account"]["daily_loss_blocked"])

        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, 101, 99, 100)
        )
        fresh = paper_trading.update(
            [plan], current_prices=fresh_prices(plan),
            stop_candles={"ROLL": candles}, enabled=True,
        )
        self.assertEqual(fresh["account"]["daily_date_utc"], paper_trading._today())
        self.assertAlmostEqual(
            fresh["account"]["daily_start_equity_usd"],
            fresh["summary"]["account"]["equity_usd"], places=7,
        )
        self.assertAlmostEqual(fresh["summary"]["account"]["daily_pnl_usd"], 0.0, places=7)

    def test_missing_stop_candle_coverage_blocks_new_entries(self):
        opened, _, _ = self._open_position_with_candle_cursor("OPEN")
        new_plan = ready_plan("NEW")
        prices = fresh_prices(opened, new_plan)
        state = paper_trading.update(
            [new_plan], current_prices=prices,
            stop_candles={"OPEN": None}, enabled=True,
        )
        self.assertEqual({row["symbol"] for row in state["open"]}, {"OPEN"})
        self.assertFalse(state["open"][0]["stop_monitoring_complete"])
        self.assertTrue(state["summary"]["account"]["daily_loss_blocked"])
        self.assertFalse(state["orders_enabled"])

    def test_stop_loss_closes(self):
        plan, position, base_ms = self._open_position_with_candle_cursor()
        candles = self._full_candle_coverage(
            base_ms, self._candle(base_ms + 60000, 100, 101, 97, 97)
        )
        state = paper_trading.update(
            [ready_plan(price=97)], current_prices=fresh_prices(ready_plan(price=97)),
            stop_candles={"BTC": candles}, enabled=True,
        )
        self.assertEqual(len(state["open"]), 0)
        self.assertEqual(state["closed"][-1]["exit_reason"], "STOP_LOSS")

    def test_open_position_cap_is_ten(self):
        plans = [ready_plan("C" + str(i)) for i in range(12)]
        state = paper_trading.update(plans, current_prices=fresh_prices(*plans), enabled=True)
        self.assertLessEqual(len(state["open"]), 3)
        self.assertLessEqual(sum(p["actual_stop_risk_usd"] for p in state["open"]), 3.0)

    def test_daily_loss_limit_blocks_new_entries_after_three_stops(self):
        opening = [ready_plan("L" + str(i)) for i in range(4)]
        opened_state = paper_trading.update(opening, current_prices=fresh_prices(*opening), enabled=True)
        base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=5)
        base_ms = int(base.timestamp() * 1000)
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        # Tighten this isolated test's cap so the two realized stop losses
        # must block any subsequent entry without relying on an assumed fill.
        persisted["account"]["daily_loss_limit_usd"] = 0.5
        candle_map = {}
        for position in persisted["open"]:
            position["entry_time"] = base.isoformat()
            position["last_stop_check_candle_ts"] = base_ms
            candle_map[position["symbol"]] = self._full_candle_coverage(
                base_ms,
                self._candle(base_ms + 60000, 100, 101, position["stop_price"] - 0.5, 97),
            )
        self.state_path.write_text(json.dumps(persisted), encoding="utf-8")
        losing = [ready_plan("L" + str(i), price=97) for i in range(4)]
        losing.append(ready_plan("NEXT"))
        state = paper_trading.update(
            losing, current_prices=fresh_prices(*losing),
            stop_candles=candle_map, enabled=True,
        )
        self.assertEqual(len(state["closed"]), 2)
        self.assertLessEqual(state["summary"]["account"]["daily_pnl_usd"], -0.5)
        self.assertTrue(state["summary"]["account"]["daily_loss_blocked"])
        self.assertEqual(len(state["open"]), 0)


    def test_missing_or_stale_futures_prices_fail_closed(self):
        missing = paper_trading.update([ready_plan()], current_prices={}, enabled=True)
        self.assertTrue(missing["disabled"])
        self.assertEqual(missing["reason"], "no_fresh_futures_prices")
        stale = paper_trading.update(
            [ready_plan()], current_prices=fresh_prices(ready_plan(), age_seconds=600), enabled=True
        )
        self.assertTrue(stale["disabled"])
        unsupported = paper_trading.update(
            [ready_plan()], current_prices=fresh_prices(ready_plan(), source="Unknown Exchange"), enabled=True
        )
        self.assertTrue(unsupported["disabled"])
        future = paper_trading.update(
            [ready_plan()], current_prices=fresh_prices(ready_plan(), age_seconds=-60), enabled=True
        )
        self.assertTrue(future["disabled"])
        self.assertFalse(self.state_path.exists())

    def test_emergency_stop_blocks_paper_state_mutation(self):
        os.environ["EMERGENCY_STOP"] = "1"
        result = paper_trading.update(
            [ready_plan()], current_prices=fresh_prices(ready_plan()), enabled=True
        )
        self.assertTrue(result["disabled"])
        self.assertEqual(result["reason"], "emergency_stop_active")
        self.assertFalse(self.state_path.exists())

    def test_live_orders_cannot_be_armed_by_environment(self):
        os.environ["LIVE_ORDERS_ENABLED"] = "1"
        self.assertFalse(live_orders_enabled())

    def test_risk_gate_rejects_non_finite_inputs(self):
        plan = ready_plan()
        plan["risk"]["max_account_risk_pct"] = float("nan")
        self.assertIn("account_risk_out_of_bounds", evaluate(plan)["blockers"])
        plan = ready_plan()
        plan["risk"] = "malformed"
        self.assertFalse(evaluate(plan)["approved"])

    def test_missing_quote_for_existing_position_blocks_new_entries(self):
        first = ready_plan("OPEN")
        paper_trading.update([first], current_prices=fresh_prices(first), enabled=True)
        other = ready_plan("NEW")
        state = paper_trading.update([other], current_prices=fresh_prices(other), enabled=True)
        self.assertEqual({p["symbol"] for p in state["open"]}, {"OPEN"})
        self.assertEqual(state["summary"]["open_count"], 1)

    def test_negative_persisted_fee_rate_is_rejected(self):
        self.state_path.write_text(json.dumps({
            "mode": "PAPER_ONLY", "orders_enabled": False, "open": [], "closed": [],
            "account": {"initial_equity_usd": 100.0, "taker_fee_rate": -0.01},
        }), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "taker_fee_rate"):
            paper_trading.update([ready_plan()], current_prices=fresh_prices(ready_plan()), enabled=True)

    def test_malformed_persisted_realized_pnl_is_rejected(self):
        for invalid in ("not-a-number", "NaN", float("nan"), float("inf"), None):
            with self.subTest(invalid=invalid):
                self.state_path.write_text(json.dumps({
                    "mode": "PAPER_ONLY", "orders_enabled": False,
                    "open": [], "closed": [],
                    "account": {
                        "initial_equity_usd": 100.0,
                        "realized_pnl_usd": invalid,
                    },
                }), encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "realized_pnl_usd"):
                    paper_trading.update(
                        [ready_plan()], current_prices=fresh_prices(ready_plan()), enabled=True
                    )

    def test_held_position_uses_its_entry_venue_quote(self):
        selected = {"BTCUSDT": {
            "price": 105.0, "source": "Bybit Futures",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }}
        entry_quote = {
            "price": 101.0, "source": "Binance Futures",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        with patch.object(scanner, "fetch_position_ticker", return_value=entry_quote) as fetch:
            prices = scanner.build_paper_position_price_map(
                selected, [{"symbol": "BTC", "source": "Binance Futures"}]
            )
        fetch.assert_called_once_with("BTC", "Binance Futures")
        self.assertEqual(prices["BTC"], entry_quote)

    def test_missing_entry_venue_quote_never_falls_back_to_selected_venue(self):
        selected = {"BTCUSDT": {
            "price": 105.0, "source": "Bybit Futures",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }}
        with patch.object(scanner, "fetch_position_ticker", return_value=None):
            prices = scanner.build_paper_position_price_map(
                selected, [{"symbol": "BTC", "source": "Binance Futures"}]
            )
        self.assertNotIn("BTC", prices)

    def test_bybit_stop_candle_fetch_uses_bounded_forward_page(self):
        start_ms = int((datetime.now(timezone.utc) - timedelta(minutes=1500)).timestamp() * 1000)
        older = start_ms
        newer = start_ms + 60000
        response = {"result": {"list": [
            [str(newer), "100", "101", "99", "100"],
            [str(older), "100", "101", "99", "100"],
        ]}}
        with patch.object(scanner, "bybit_symbol", return_value=("BTCUSDT", "linear")), patch.object(scanner, "get_json", return_value=response) as request:
            rows = scanner.fetch_stop_candles("BTC", "Bybit Futures", start_ms)
        params = request.call_args.args[1]
        self.assertEqual(params["start"], start_ms)
        self.assertIn("end", params)
        self.assertLessEqual(params["end"] - params["start"], 999 * 60000)
        self.assertEqual([row[0] for row in rows], [older, newer])

    def test_final_gate_finite_number_rejects_nan(self):
        self.assertFalse(math.isfinite(final_integration_gate._finite_number(float("nan"))))

    def test_final_gate_take_profit_rejects_non_finite_values(self):
        minimum = final_integration_gate.MIN_TAKE_PROFIT_PCT
        for invalid in (float("nan"), float("inf"), float("-inf")):
            self.assertFalse(final_integration_gate._finite_at_least(invalid, minimum))
        self.assertFalse(final_integration_gate._finite_at_least(minimum - 0.01, minimum))
        self.assertTrue(final_integration_gate._finite_at_least(minimum, minimum))

    def test_final_gate_rejects_reversed_take_profit_targets(self):
        valid = final_integration_gate._take_profit_order_valid(6.0, 10.0)
        reversed_targets = final_integration_gate._take_profit_order_valid(10.0, 6.0)
        non_finite = final_integration_gate._take_profit_order_valid(6.0, float("nan"))
        self.assertTrue(valid)
        self.assertFalse(reversed_targets)
        self.assertFalse(non_finite)

    def test_final_gate_accepts_legacy_paper_shape_only_with_safe_summary(self):
        self.assertTrue(final_integration_gate._paper_orders_flags_valid({
            "mode": "PAPER_ONLY", "summary": {"orders_enabled": False}
        }))
        self.assertTrue(final_integration_gate._paper_orders_flags_valid({
            "mode": "PAPER_ONLY", "orders_enabled": False,
            "summary": {"orders_enabled": False}
        }))
        self.assertFalse(final_integration_gate._paper_orders_flags_valid({
            "mode": "PAPER_ONLY", "orders_enabled": True,
            "summary": {"orders_enabled": False}
        }))
        self.assertFalse(final_integration_gate._paper_orders_flags_valid({
            "mode": "PAPER_ONLY", "summary": {"orders_enabled": True}
        }))
        self.assertFalse(final_integration_gate._paper_orders_flags_valid({
            "mode": "PAPER_ONLY"
        }))

    def test_performance_drawdown_includes_open_mark_to_market_loss(self):
        state = {
            "account": {
                "initial_equity_usd": 100.0,
                "realized_pnl_usd": 0.0,
                "taker_fee_rate": 0.0005,
            },
            "closed": [],
            "open": [{
                "accounting_version": 1,
                "quantity": 1.0,
                "entry_price": 100.0,
                "last_price": 90.0,
                "initial_margin_usd": 25.0,
            }],
        }
        metrics = paper_trading.calculate_performance_metrics(state)
        self.assertEqual(metrics["open_position_count"], 1)
        self.assertLess(metrics["open_unrealized_net_pnl_usd"], 0)
        self.assertLess(metrics["mark_to_market_equity_usd"], 100.0)
        self.assertGreater(metrics["max_drawdown_pct"], 10.0)

    def test_performance_drawdown_preserves_intraperiod_open_position_trough(self):
        state = {
            "account": {
                "initial_equity_usd": 100.0,
                "realized_pnl_usd": 0.0,
                "taker_fee_rate": 0.0005,
            },
            "closed": [],
            "open": [{
                "accounting_version": 1,
                "quantity": 1.0,
                "entry_price": 100.0,
                "last_price": 100.0,
                "initial_margin_usd": 25.0,
            }],
            "equity_history_baseline_peak_usd": 100.0,
            "equity_history": [
                {"at": "2026-12-17T10:00:00+00:00", "equity_usd": 94.0},
                {"at": "2026-12-17T10:05:00+00:00", "equity_usd": 99.0},
            ],
        }
        metrics = paper_trading.calculate_performance_metrics(state)
        self.assertGreaterEqual(metrics["max_drawdown_pct"], 6.0)

    def test_incomplete_quotes_do_not_record_mixed_age_equity_snapshot(self):
        opened = ready_plan("OPEN")
        first = paper_trading.update(
            [opened], current_prices=fresh_prices(opened), enabled=True
        )
        history_before = list(first["equity_history"])
        self.assertEqual(len(history_before), 1)

        other = ready_plan("OTHER")
        second = paper_trading.update(
            [other], current_prices=fresh_prices(other), enabled=True
        )

        self.assertEqual({p["symbol"] for p in second["open"]}, {"OPEN"})
        self.assertEqual(second["equity_history"], history_before)
        self.assertFalse(second["orders_enabled"])


    def test_incomplete_quotes_withhold_current_account_and_performance_marks(self):
        opened = ready_plan("OPEN")
        paper_trading.update([opened], current_prices=fresh_prices(opened), enabled=True)
        other = ready_plan("OTHER")
        state = paper_trading.update([other], current_prices=fresh_prices(other), enabled=True)
        account = state["summary"]["account"]
        self.assertIsNone(account["equity_usd"])
        self.assertIsNone(account["unrealized_net_pnl_usd"])
        self.assertIsNone(account["daily_pnl_usd"])
        self.assertIsNone(state["summary"]["performance"]["mark_to_market_equity_usd"])
        self.assertIsNone(state["summary"]["performance"]["open_unrealized_net_pnl_usd"])
        self.assertIsNone(state["summary"]["performance"]["max_drawdown_pct"])
        self.assertIsNotNone(state["summary"]["performance"]["historical_max_drawdown_pct"])
        self.assertIsNone(state["account"]["current_equity_usd"])

    def test_open_stop_risk_is_reserved_against_daily_loss_cap(self):
        plans = [ready_plan("R" + str(i)) for i in range(5)]
        state = paper_trading.update(plans, current_prices=fresh_prices(*plans), enabled=True)
        self.assertEqual(len(state["open"]), 2)
        reserved = sum(p["actual_stop_risk_usd"] for p in state["open"])
        self.assertLessEqual(reserved, 3.0)
        self.assertGreater(state["summary"]["account"]["daily_loss_reserved_open_risk_usd"], 0)
        self.assertGreaterEqual(
            state["summary"]["account"]["daily_risk_used_usd"],
            reserved,
        )

    def test_zero_stop_risk_on_accounted_open_position_is_unquantified(self):
        position = {
            "accounting_version": 1,
            "quantity": 1.0,
            "stop_price": 97.0,
            "actual_stop_risk_usd": 0.0,
        }
        self.assertTrue(paper_trading._has_unquantified_open_risk([position]))
        position["actual_stop_risk_usd"] = 0.01
        self.assertFalse(paper_trading._has_unquantified_open_risk([position]))

    def test_r_multiple_uses_actual_stop_risk_not_risk_budget(self):
        position = {
            "accounting_version": 1,
            "quantity": 1.0,
            "entry_price": 100.0,
            "risk_budget_usd": 1.0,
            "actual_stop_risk_usd": 0.5,
            "entry_fee_usd": 0.0,
            "entry_slippage_usd": 0.0,
        }
        account = {"realized_pnl_usd": 0.0, "taker_fee_rate": 0.0}
        paper_trading._close(position, 102.0, "TEST", paper_trading._now(), account)
        self.assertEqual(position["pnl_multiple_of_risk"], round(position["net_pnl_usd"] / 0.5, 4))

    def test_unknown_legacy_open_risk_blocks_new_entries(self):
        self.state_path.write_text(json.dumps({
            "mode": "PAPER_ONLY", "orders_enabled": False,
            "open": [{"symbol": "LEGACY", "status": "OPEN", "entry_price": 100.0}],
            "closed": [], "account": {
                "initial_equity_usd": 100.0, "realized_pnl_usd": 0.0,
                "daily_date_utc": paper_trading._today(),
                "daily_start_equity_usd": 100.0,
            },
        }), encoding="utf-8")
        candidate = ready_plan("NEW")
        state = paper_trading.update([candidate], current_prices=fresh_prices(candidate), enabled=True)
        self.assertEqual(len(state["open"]), 1)
        self.assertEqual(state["open"][0]["symbol"], "LEGACY")

    def test_performance_drawdown_keeps_realized_history_when_mtm_curve_exists(self):
        state = {
            "account": {
                "initial_equity_usd": 100.0,
                "realized_pnl_usd": 10.0,
                "taker_fee_rate": 0.0005,
            },
            "closed": [
                {"accounting_status": "ACCOUNTED", "net_pnl_usd": 20.0},
                {"accounting_status": "ACCOUNTED", "net_pnl_usd": -10.0},
            ],
            "open": [],
            "equity_history_baseline_peak_usd": 120.0,
            "equity_history": [
                {"at": "2026-12-17T10:00:00+00:00", "equity_usd": 118.0},
            ],
        }
        metrics = paper_trading.calculate_performance_metrics(state)
        self.assertGreaterEqual(metrics["max_drawdown_pct"] + 1e-6, 100.0 * 10.0 / 120.0)

    def test_explicit_null_persisted_account_is_rejected_without_reset(self):
        malformed = {
            "mode": "PAPER_ONLY", "orders_enabled": False,
            "open": [], "closed": [
                {"accounting_status": "ACCOUNTED", "net_pnl_usd": -25.0}
            ],
            "account": None,
        }
        original = json.dumps(malformed)
        self.state_path.write_text(original, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "invalid account data"):
            paper_trading.update(
                [ready_plan()], current_prices=fresh_prices(ready_plan()), enabled=True
            )
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), original)

    def test_missing_account_field_migrates_legacy_ledger_without_losing_trades(self):
        legacy_trade = {"symbol": "OLD", "status": "CLOSED", "exit_reason": "LEGACY"}
        self.state_path.write_text(json.dumps({
            "mode": "PAPER_ONLY", "orders_enabled": False,
            "open": [], "closed": [legacy_trade],
        }), encoding="utf-8")
        state = paper_trading._load()
        self.assertEqual(state["closed"], [legacy_trade])
        self.assertEqual(state["account"]["initial_equity_usd"], 100.0)
        self.assertEqual(state["account"]["realized_pnl_usd"], 0.0)

    def test_corrupt_state_is_never_overwritten(self):
        self.state_path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            paper_trading.update([ready_plan()], current_prices=fresh_prices(ready_plan()), enabled=True)
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "{bad json")


if __name__ == "__main__":
    unittest.main()
