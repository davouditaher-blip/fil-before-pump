import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / ".github" / "scripts"))
from build_scan_report import build_report, render_markdown


class BuildScanReportTests(unittest.TestCase):
    def test_aggregate_counts_and_safety_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wallet_quality.json").write_text(json.dumps({"w1": {}, "w2": {}}))
            (root / "wallet_clusters.json").write_text(json.dumps({"assets": {"BTC": {}, "ETH": {}}}))
            (root / "trade_readiness.json").write_text(json.dumps({
                "candidate_count": 4, "paper_ready_count": 1, "orders_enabled": False
            }))
            (root / "paper_trades.json").write_text(json.dumps({
                "open": [{}], "closed": [{}, {}], "summary": {"orders_enabled": False}
            }))
            env = {
                "BOT_RANK_RANGE": "top100",
                "BOT_FILTER": "smart",
                "LIVE_ORDERS_ENABLED": "False",
                "PAPER_TRADING_ENABLED": "0",
                "GITHUB_RUN_ID": "123",
                "STAGE_SCANNER_PASS": "success",
            }
            report = build_report(root, env)
            self.assertEqual(report["summary"]["wallet_quality_profiles"], 2)
            self.assertEqual(report["summary"]["wallet_cluster_assets"], 2)
            self.assertEqual(report["summary"]["candidate_count"], 4)
            self.assertEqual(report["summary"]["paper_ready_count"], 1)
            self.assertEqual(report["summary"]["paper_open_positions"], 1)
            self.assertTrue(report["safety"]["workflow_safety_flags_valid"])
            self.assertEqual(report["selection"]["rank_range"], "top100")
            self.assertEqual(report["stages"]["scanner_pass"], "success")
            self.assertIn("Scan Run Report", render_markdown(report))

    def test_missing_data_is_unavailable_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = build_report(Path(tmp), {
                "LIVE_ORDERS_ENABLED": "False",
                "PAPER_TRADING_ENABLED": "0",
            })
            self.assertIsNone(report["summary"]["candidate_count"])
            self.assertEqual(report["available_outputs"], [])
            self.assertTrue(report["safety"]["workflow_safety_flags_valid"])

    def test_safety_violation_is_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = build_report(Path(tmp), {
                "LIVE_ORDERS_ENABLED": "true",
                "PAPER_TRADING_ENABLED": "1",
            })
            self.assertFalse(report["safety"]["workflow_safety_flags_valid"])


if __name__ == "__main__":
    unittest.main()
