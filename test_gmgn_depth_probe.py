import unittest
from unittest.mock import patch

import gmgn_depth_probe as probe


class GMGNDepthProbeTests(unittest.TestCase):
    def test_cli_notice_and_pretty_json_are_parsed(self):
        raw = '[gmgn-cli] Notice: neutralized metadata\n{\n  "activities": [],\n  "next": null\n}'
        self.assertEqual(probe.parse_cli_json(raw)["activities"], [])

    def test_activity_envelope_uses_activities_and_top_level_next(self):
        rows, cursor, pagination = probe.unwrap_activity({
            "activities": [{"tx_hash": "one"}],
            "next": "opaque-cursor"
        })
        self.assertEqual(len(rows), 1)
        self.assertEqual(cursor, "opaque-cursor")

    def test_probe_follows_cursor_and_measures_event_span(self):
        probe.WALLET = "0xabc"
        probe.CHAIN = "eth"
        probe.LIMIT = 50
        probe.MAX_PAGES = 10
        first_ts = 1_700_000_000
        second_ts = first_ts - 86400 * 12
        pages = [
            {"activities": [
                {"tx_hash": "new", "timestamp": first_ts, "side": "buy"},
                {"tx_hash": "duplicate", "timestamp": first_ts - 10, "side": "sell"}
            ], "next": "cursor-1"},
            {"activities": [
                {"tx_hash": "duplicate", "timestamp": first_ts - 10, "side": "sell"},
                {"tx_hash": "old", "timestamp": second_ts, "side": "buy"}
            ], "next": None}
        ]
        calls = []
        def fake_call(chain, wallet, limit, cursor):
            calls.append(cursor)
            return pages[len(calls) - 1]

        with patch.object(probe, "call_activity", side_effect=fake_call), patch.object(probe.time, "sleep"):
            report = probe.probe()

        chain = report["by_chain"]["eth"]
        self.assertEqual(calls, [None, "cursor-1"])
        self.assertTrue(chain["pagination_detected"])
        self.assertTrue(chain["pagination_verified"])
        self.assertEqual(chain["cursor_followed_pages"], 1)
        self.assertEqual(chain["pages"], 2)
        self.assertEqual(chain["duplicate_event_ids"], 1)
        self.assertEqual(chain["unique_event_ids"], 3)
        self.assertEqual(chain["span_days"], 12.0)
        self.assertTrue(report["read_only"])
        self.assertFalse(report["orders_enabled"])
        self.assertFalse(report["writes_history"])

    def test_full_page_without_cursor_is_not_declared_complete(self):
        probe.WALLET = "0xabc"
        probe.CHAIN = "eth"
        probe.LIMIT = 2
        probe.MAX_PAGES = 10
        with patch.object(probe, "call_activity", return_value={
            "activities": [
                {"tx_hash": "a", "timestamp": 1_700_000_000, "side": "buy"},
                {"tx_hash": "b", "timestamp": 1_699_999_000, "side": "sell"}
            ],
            "next": None
        }):
            report = probe.probe()
        chain = report["by_chain"]["eth"]
        self.assertFalse(chain["pagination_exhausted"])
        self.assertEqual(chain["stop_reason"], "full_page_without_cursor_unverified")


if __name__ == "__main__":
    unittest.main()
