import unittest

import gmgn_layer
import scanner


def trade(tx="", price=1.0, timestamp=1_800_000_000, trade_timestamp=None):
    row = {
        "maker": "wallet",
        "base_address": "TokenABC",
        "timestamp": timestamp,
        "chain": "sol",
        "side": "buy",
        "amount_usd": 10,
        "price_usd": price,
        "price_change": 1.0,
        "base_token": {"symbol": "TOK"},
    }
    if tx:
        row["transaction_hash"] = tx
    if trade_timestamp is not None:
        row["trade_timestamp"] = trade_timestamp
    return row


class GMGNHistoryMergeTests(unittest.TestCase):
    def test_different_transaction_hashes_are_never_merged(self):
        history = {}
        gmgn_layer.update_history([trade("tx-1", 1.0), trade("tx-2", 1.0)], history)
        self.assertEqual(len(history["wallet"]), 2)
        self.assertEqual({row["transaction_hash"] for row in history["wallet"]}, {"tx-1", "tx-2"})

    def test_different_prices_without_transaction_hash_are_preserved(self):
        history = {}
        gmgn_layer.update_history([trade("", 1.0), trade("", 1.1)], history)
        self.assertEqual(len(history["wallet"]), 2)
        self.assertEqual({row["price_usd"] for row in history["wallet"]}, {1.0, 1.1})

    def test_scanner_identity_keeps_distinct_transaction_hashes(self):
        first = {"chain": "eth", "tx_hash": "tx-1", "timestamp": 1000, "address": "0xabc"}
        second = {"chain": "eth", "tx_hash": "tx-2", "timestamp": 1000, "address": "0xabc"}
        self.assertNotEqual(scanner._gmgn_history_key(first), scanner._gmgn_history_key(second))

    def test_scanner_identity_keeps_distinct_same_second_prices(self):
        first = {"chain": "sol", "address": "Token", "timestamp": 1000, "side": "buy", "amount_usd": 5, "price_usd": 0.5}
        second = dict(first, price_usd=0.6)
        self.assertNotEqual(scanner._gmgn_history_key(first), scanner._gmgn_history_key(second))

    def test_exact_duplicate_without_transaction_hash_is_compacted(self):
        history = {}
        gmgn_layer.update_history([trade("", 1.0), trade("", 1.0)], history)
        self.assertEqual(len(history["wallet"]), 1)

    def test_trade_timestamp_is_preferred_when_persisting_history(self):
        history = {}
        gmgn_layer.update_history([trade("tx-time", timestamp=900, trade_timestamp=100)], history)
        self.assertEqual(history["wallet"][0]["trade_timestamp"], 100)

    def test_build_signals_uses_trade_timestamp_for_latest_trade(self):
        older_buy = trade("tx-buy", timestamp=900, trade_timestamp=100)
        newer_sell = trade("tx-sell", timestamp=100, trade_timestamp=200)
        newer_sell["side"] = "sell"
        signal = gmgn_layer.build_signals([older_buy, newer_sell])[0]
        self.assertEqual(signal["latest_side"], "sell")
        self.assertEqual(signal["latest_ts"], 200)

    def test_scanner_history_sort_prefers_trade_timestamp(self):
        self.assertEqual(scanner._history_sort_timestamp({"timestamp": 900, "trade_timestamp": 100}), 100)

    def test_futures_execution_price_never_falls_back_to_spot(self):
        self.assertEqual(scanner.futures_execution_price({"price": 12.5}), 12.5)
        self.assertEqual(scanner.futures_execution_price({"price": 0, "spot_price": 99}), 0.0)
        self.assertEqual(scanner.futures_execution_price({}), 0.0)


if __name__ == "__main__":
    unittest.main()
