import json
import tempfile
import unittest
from pathlib import Path

import validate_gmgn_history_preservation as guard


class GMGNHistoryPreservationTests(unittest.TestCase):
    def test_additions_and_field_enrichment_preserve_old_events(self):
        before = {"0x" + "a" * 40: [
            {"chain": "eth", "transaction_hash": "0xABC", "timestamp": 1000, "side": "buy"}
        ]}
        after = {"0x" + "A" * 40: [
            {"chain": "eth", "transaction_hash": "0xabc", "timestamp": 1000, "side": "buy", "symbol": "TOK"},
            {"chain": "eth", "transaction_hash": "0xdef", "timestamp": 2000, "side": "sell"},
        ]}
        result = guard.compare_histories(before, after)
        self.assertTrue(result["preserved"])
        self.assertEqual(result["baseline_rows"], 1)
        self.assertEqual(result["current_rows"], 2)

    def test_deleted_old_event_fails_closed(self):
        before = {"wallet": [
            {"chain": "sol", "address": "TokenABC", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.5}
        ]}
        after = {"wallet": []}
        result = guard.compare_histories(before, after)
        self.assertFalse(result["preserved"])
        self.assertEqual(result["missing_row_instances"], 1)

    def test_exact_duplicate_compaction_is_allowed(self):
        event = {"chain": "eth", "address": "0xabc", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.5}
        before = {"wallet": [dict(event), dict(event)]}
        after = {"wallet": [dict(event)]}
        self.assertTrue(guard.compare_histories(before, after)["preserved"])

    def test_distinct_price_observation_is_not_silently_removed(self):
        before = {"wallet": [
            {"chain": "sol", "address": "TokenABC", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.5},
            {"chain": "sol", "address": "TokenABC", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.6},
        ]}
        after = {"wallet": [before["wallet"][0]]}
        self.assertFalse(guard.compare_histories(before, after)["preserved"])

    def test_solana_token_address_case_is_preserved(self):
        before = {"wallet": [
            {"chain": "sol", "address": "AbC", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.5}
        ]}
        after = {"wallet": [
            {"chain": "sol", "address": "abc", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.5}
        ]}
        self.assertFalse(guard.compare_histories(before, after)["preserved"])

    def test_metadata_loss_fails_closed_even_when_event_identity_survives(self):
        before = {"wallet": [{
            "chain": "eth",
            "transaction_hash": "tx-1",
            "timestamp": 1000,
            "trade_timestamp": 1000,
            "peak_multiple": 4.0,
            "maker_tags": ["smart_money"],
        }]}
        after = {"wallet": [{
            "chain": "eth",
            "transaction_hash": "tx-1",
            "timestamp": 1000,
            "peak_multiple": 1.0,
            "maker_tags": [],
        }]}
        result = guard.compare_histories(before, after)
        self.assertFalse(result["preserved"])
        self.assertFalse(result["metadata_preserved"])
        self.assertIn("trade_timestamp", result["metadata_loss_counts_by_field"])
        self.assertIn("peak_multiple", result["metadata_loss_counts_by_field"])
        self.assertIn("maker_tags", result["metadata_loss_counts_by_field"])

    def test_zero_valued_open_close_metadata_change_fails_closed(self):
        before = {"wallet": [{
            "chain": "base",
            "transaction_hash": "tx-open-close",
            "timestamp": 1000,
            "side": "buy",
            "is_open_or_close": 0,
        }]}
        after = {"wallet": [{
            "chain": "base",
            "transaction_hash": "tx-open-close",
            "timestamp": 1000,
            "side": "buy",
            "is_open_or_close": 1,
        }]}
        result = guard.compare_histories(before, after)
        self.assertFalse(result["preserved"])
        self.assertEqual(result["metadata_loss_counts_by_field"]["is_open_or_close"], 1)

    def test_invalid_history_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "bad.json"
            path.write_text(json.dumps([]), encoding="utf-8")
            with self.assertRaises(ValueError):
                guard.load_history(path)


if __name__ == "__main__":
    unittest.main()
