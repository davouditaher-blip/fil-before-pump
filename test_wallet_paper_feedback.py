"""Regression tests for accounted-only wallet paper feedback."""
import unittest

import wallet_paper_feedback as feedback


class TestWalletPaperFeedback(unittest.TestCase):
    def test_legacy_and_unaccounted_trades_do_not_affect_wallet_stats(self):
        state = {
            "mode": "PAPER_ONLY",
            "orders_enabled": False,
            "closed": [
                {"symbol": "OLD", "pnl_pct": 90, "signal_wallets": ["0xabc"]},
                {"symbol": "NEW", "accounting_status": "LEGACY_UNSIZED",
                 "pnl_pct": 70, "signal_wallets": ["0xabc"]},
                {"symbol": "GOOD", "accounting_status": "ACCOUNTED",
                 "net_pnl_pct": 5, "signal_wallets": ["0xabc"]},
            ],
        }
        result = feedback.build_feedback(state)
        self.assertEqual(result["accounted_feedback_trade_count"], 1)
        self.assertEqual(result["excluded_unaccounted_trade_count"], 2)
        self.assertEqual(result["wallets"][0]["closed_trades"], 1)
        self.assertEqual(result["wallets"][0]["avg_net_pnl_pct"], 5.0)

    def test_accounted_trade_without_finite_net_return_is_excluded(self):
        state = {"mode": "PAPER_ONLY", "orders_enabled": False, "closed": [
            {"symbol": "A", "accounting_status": "ACCOUNTED", "pnl_pct": 99,
             "net_pnl_pct": None, "signal_wallets": ["0xabc"]},
            {"symbol": "B", "accounting_status": "ACCOUNTED", "net_pnl_pct": float("nan"),
             "signal_wallets": ["0xabc"]},
        ]}
        result = feedback.build_feedback(state)
        self.assertEqual(result["accounted_feedback_trade_count"], 0)
        self.assertEqual(result["excluded_invalid_net_return_count"], 2)
        self.assertEqual(result["wallets"], [])

    def test_wallet_identity_includes_chain_when_no_explicit_identity(self):
        state = {"mode": "PAPER_ONLY", "orders_enabled": False, "closed": [
            {"symbol": "A", "accounting_status": "ACCOUNTED", "net_pnl_pct": 1,
             "signal_wallets": [
                 {"wallet": "0xabc", "chain": "Ethereum"},
                 {"wallet": "0xabc", "chain": "Solana"},
             ]},
        ]}
        result = feedback.build_feedback(state)
        self.assertEqual(
            {row["wallet"] for row in result["wallets"]},
            {"ethereum:0xabc", "solana:0xabc"},
        )

    def test_execution_enabled_state_is_rejected(self):
        with self.assertRaises(ValueError):
            feedback.build_feedback({"mode": "PAPER_ONLY", "orders_enabled": True, "closed": []})


    def test_missing_or_invalid_safety_flags_are_rejected(self):
        for state in (
            {"orders_enabled": False, "closed": []},
            {"mode": "PAPER_ONLY", "closed": []},
            {"mode": "LIVE", "orders_enabled": False, "closed": []},
            {"mode": "PAPER_ONLY", "orders_enabled": 0, "closed": []},
        ):
            with self.subTest(state=state):
                with self.assertRaises(ValueError):
                    feedback.build_feedback(state)

    def test_invalid_closed_collection_is_rejected(self):
        with self.assertRaises(ValueError):
            feedback.build_feedback({"mode": "PAPER_ONLY", "orders_enabled": False, "closed": {}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
