"""Net-of-fees-and-slippage reporting regression tests."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paper_performance
import wallet_paper_feedback


class NetPaperReportingTests(unittest.TestCase):
    def test_paper_report_keeps_legacy_fallback_but_wallet_feedback_is_accounted_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "paper_trades.json"
            state.write_text(json.dumps({"mode": "PAPER_ONLY", "orders_enabled": False, "closed": [
                {"symbol": "BTC", "accounting_status": "ACCOUNTED", "pnl_pct": 10.0,
                 "net_pnl_pct": -2.0, "net_pnl_usd": -1.0, "wallet_proven": 1,
                 "wallet_shared": 1, "wallet_conviction_score": 20,
                 "signal_wallets": ["wallet-a"]},
                {"symbol": "ETH", "accounting_status": "LEGACY_UNSIZED", "pnl_pct": 3.0,
                 "wallet_proven": 1, "wallet_shared": 1, "wallet_conviction_score": 20,
                 "signal_wallets": ["wallet-a"]},
            ]}), encoding="utf-8")
            paper_out = root / "paper_performance.json"
            feedback_out = root / "wallet_paper_feedback.json"
            with patch.object(paper_performance, "STATE", state), patch.object(paper_performance, "OUT", paper_out):
                report = paper_performance.build()
            self.assertEqual(report["avg_pnl_pct"], 0.5)
            self.assertEqual(report["wins"], 1)
            self.assertEqual(report["losses"], 1)
            with patch.object(wallet_paper_feedback, "PAPER", state), patch.object(wallet_paper_feedback, "OUT", feedback_out):
                wallet_paper_feedback.main()
            feedback = json.loads(feedback_out.read_text(encoding="utf-8"))
            self.assertEqual(feedback["accounted_feedback_trade_count"], 1)
            self.assertEqual(feedback["excluded_unaccounted_trade_count"], 1)
            self.assertEqual(feedback["groups"][0]["avg_net_pnl_pct"], -2.0)
            self.assertEqual(feedback["wallets"][0]["avg_net_pnl_pct"], -2.0)


if __name__ == "__main__":
    unittest.main()
