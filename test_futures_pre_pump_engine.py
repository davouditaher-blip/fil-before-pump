import unittest

from futures_pre_pump_engine import BUCKET_CAPS, SCORE_MAX, score_candidate


class FuturesPrePumpEngineTests(unittest.TestCase):
    def candidate(self):
        return {
            "wallet_conviction_score": 24,
            "wallet_provider": "GMGN",
            "wallet_unique_active_count": 4,
            "wallet_unique_proven_count": 2,
            "wallet_unique_shared_count": 2,
            "wallet_exit_pressure": 0,
            "wallet_pre_pump_proof_rate": 66.7,
            "vol_changes": {"1d": 18, "2d": 12, "3d": 4},
            "futures_derivatives": {
                "open_interest_change_pct": 8,
                "funding_rate": 0.0001,
                "taker_buy_sell_ratio": 1.18,
                "exchange_count": 3,
                "source": "test",
            },
            "futures_change24": 2.2,
            "ch7": 9,
            "quote": {"market_cap": 250_000_000},
            "current_volume": 35_000_000,
            "coin_metadata": {
                "circulating_supply": 60,
                "total_supply": 100,
                "max_supply": 110,
            },
        }

    def test_scale_and_caps(self):
        self.assertEqual(sum(BUCKET_CAPS.values()), SCORE_MAX)
        self.assertEqual(SCORE_MAX, 100)

    def test_strong_candidate_is_scored_and_covered(self):
        result = score_candidate(self.candidate())
        self.assertGreaterEqual(result["pre_pump_score"], 75)
        self.assertEqual(result["pre_pump_coverage_pct"], 100)
        self.assertEqual(result["pre_pump_state"], "PRE_PUMP_STRONG")
        self.assertFalse(result["pre_pump_orders_enabled"])

    def test_missing_derivatives_never_claims_full_coverage(self):
        candidate = self.candidate()
        candidate.pop("futures_derivatives")
        result = score_candidate(candidate)
        self.assertLess(result["pre_pump_coverage_pct"], 100)
        self.assertNotEqual(result["pre_pump_state"], "PRE_PUMP_STRONG")

    def test_late_move_is_not_a_pre_pump_signal(self):
        candidate = self.candidate()
        candidate["futures_change24"] = 19
        result = score_candidate(candidate)
        self.assertEqual(result["pre_pump_state"], "LATE_MOVE")

    def test_missing_data_is_not_fabricated(self):
        result = score_candidate({"symbol": "EMPTY"})
        self.assertEqual(result["pre_pump_score"], 0)
        self.assertEqual(result["pre_pump_coverage_pct"], 0)
        self.assertEqual(result["pre_pump_state"], "INSUFFICIENT_DATA")

    def test_empty_derivatives_snapshot_is_not_counted_as_coverage(self):
        candidate = self.candidate()
        candidate["futures_derivatives"] = {
            "open_interest_change_pct": None,
            "open_interest_usd": None,
            "funding_rate": None,
            "taker_buy_sell_ratio": None,
            "exchange_count": 1,
        }
        result = score_candidate(candidate)
        self.assertLess(result["pre_pump_coverage_pct"], 100)

    def test_zero_wallet_score_without_provider_is_not_covered(self):
        candidate = self.candidate()
        candidate.pop("wallet_provider")
        result = score_candidate(candidate)
        self.assertEqual(result["pre_pump_components"]["wallet"], 0)
        self.assertLess(result["pre_pump_coverage_pct"], 100)


if __name__ == "__main__":
    unittest.main()
