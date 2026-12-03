import json, os, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from pathlib import Path
import wallet_trade_backfill as b
import gmgn_layer as gmgn

class GMGNBackfillTests(unittest.TestCase):
    def test_chain_selection_limits_backfill_to_requested_network(self):
        with patch.dict(os.environ, {"BACKFILL_CHAIN": "sol"}):
            self.assertEqual(b.selected_chains(), ("sol",))
        with patch.dict(os.environ, {"BACKFILL_CHAIN": "eth"}):
            self.assertEqual(b.selected_chains(), ("eth",))
        with patch.dict(os.environ, {"BACKFILL_CHAIN": "unknown"}):
            with self.assertRaises(SystemExit):
                b.selected_chains()

    def test_parse_cli_output(self):
        obj = b.parse_output("progress" + chr(10) + '{"activities": [], "next": null}' + chr(10))
        self.assertEqual(obj["activities"], [])

    def test_parse_pretty_printed_json(self):
        payload = """{
  "data": {
    "activities": [{"id": "x"}],
    "next": "cursor-2"
  }
}"""
        self.assertEqual(b.parse_output(payload)["data"]["next"], "cursor-2")

    def test_documented_activities_and_cursor(self):
        rows, cursor, more, last = b.extract_rows_cursor({"activities": [{"tx_hash": "abc"}], "next": "c2"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(cursor, "c2")
        self.assertIsNone(more)
        self.assertIsNone(last)

    def test_nested_activity_cursor_is_supported(self):
        rows, cursor, more, last = b.extract_rows_cursor({"data": {"activities": [{"id": "x"}], "next": "cursor-3"}})
        self.assertEqual(rows, [{"id": "x"}])
        self.assertEqual(cursor, "cursor-3")

    def test_merge_sorts_iso_and_epoch_timestamps_without_crashing(self):
        rows = b.merge_rows(
            [{"tx_hash": "later", "timestamp": "2026-01-01T00:00:00Z"}],
            [{"tx_hash": "earlier", "timestamp": 1000}],
        )
        self.assertEqual([row["tx_hash"] for row in rows], ["earlier", "later"])

    def test_legacy_shapes(self):
        self.assertEqual(b.extract_rows_cursor({"list": [{"id": "1"}]})[0], [{"id": "1"}])
        self.assertEqual(b.extract_rows_cursor({"data": {"activities": [{"id": "2"}]}})[0], [{"id": "2"}])

    def test_malformed_response_is_not_empty_history(self):
        with self.assertRaises(b.BackfillError):
            b.extract_rows_cursor({"error": "rate limit"})

    def test_merge_preserves_fields(self):
        rows = b.merge_rows([{"tx_hash": "0xABC", "old": "keep"}], [{"tx_hash": "0xabc", "new": "keep"}])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["old"], "keep")
        self.assertEqual(rows[0]["new"], "keep")

    def test_wallet_and_token_identity_respects_chain_case_rules(self):
        self.assertNotEqual(b.wallet_key("sol", "AbC"), b.wallet_key("sol", "abc"))
        self.assertEqual(b.wallet_key("eth", "0xAbC"), b.wallet_key("eth", "0xabc"))
        sol_rows = b.merge_rows(
            [{"chain": "sol", "timestamp": 1, "token_address": "AbC", "side": "buy", "amount_usd": 1}],
            [{"chain": "sol", "timestamp": 1, "token_address": "abc", "side": "buy", "amount_usd": 1}],
        )
        self.assertEqual(len(sol_rows), 2)

    def test_explicit_final_page_marker_stops_even_if_cursor_is_present(self):
        calls = []
        def runner(chain, wallet, limit, cursor):
            calls.append(cursor)
            return {"activities": [{"tx_hash": "a"}, {"tx_hash": "b"}],
                    "next": "stale-cursor", "has_more": False}
        with tempfile.TemporaryDirectory() as d:
            result = b.fetch_chain("sol", "wallet", 2, out_dir=Path(d), runner=runner)
        self.assertEqual(calls, [None])
        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["fetched"], 2)

    def test_paginated_fetch_merges_prior_archive(self):
        pages = [
            {"activities": [{"tx_hash": "a", "timestamp": 10}], "next": "c2"},
            {"activities": [{"tx_hash": "b", "timestamp": 20}], "next": None},
        ]
        def runner(chain, wallet, limit, cursor):
            return pages.pop(0)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            archive = root / "sol_wallet.json"
            archive.write_text(json.dumps({"wallet": "wallet", "chain": "sol", "records": [{"tx_hash": "old", "timestamp": 1}]}))
            result = b.fetch_chain("sol", "wallet", 100, out_dir=root, runner=runner)
            saved = json.loads(archive.read_text())
            status = json.loads((root / "sol_wallet.status.json").read_text())
            self.assertEqual(result["pages"], 2)
            self.assertEqual(saved["total_records"], 3)
            self.assertEqual(status["status"], "complete")
            self.assertFalse((root / "sol_wallet.partial.json").exists())

    def test_full_page_without_cursor_does_not_overwrite_archive(self):
        def runner(chain, wallet, limit, cursor):
            return {"activities": [{"tx_hash": str(i)} for i in range(limit)]}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            archive = root / "sol_wallet.json"
            archive.write_text(json.dumps({"wallet": "wallet", "chain": "sol", "records": [{"tx_hash": "old"}]}))
            with self.assertRaises(b.BackfillError):
                b.fetch_chain("sol", "wallet", 2, out_dir=root, runner=runner)
            self.assertEqual(json.loads(archive.read_text())["records"], [{"tx_hash": "old"}])
            self.assertEqual(len(json.loads((root / "sol_wallet.partial.json").read_text())["records"]), 2)

    def test_same_transaction_keeps_distinct_asset_legs_and_sides(self):
        rows = b.merge_rows(
            [
                {"tx_hash": "0xabc", "chain": "eth", "token_address": "0xaaa", "side": "buy", "amount_usd": 10, "price_usd": 1},
                {"tx_hash": "0xabc", "chain": "eth", "token_address": "0xbbb", "side": "buy", "amount_usd": 10, "price_usd": 1},
                {"tx_hash": "0xabc", "chain": "eth", "token_address": "0xaaa", "side": "sell", "amount_usd": 10, "price_usd": 1},
            ]
        )
        self.assertEqual(len(rows), 3)

    def test_zero_is_open_close_metadata_is_preserved(self):
        rows = b.merge_rows(
            [{"tx_hash": "0xabc", "is_open_or_close": 0}],
            [{"tx_hash": "0xabc", "is_open_or_close": 1}],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["is_open_or_close"], 0)

        restored = b.merge_rows(
            [{"tx_hash": "0xdef", "is_open_or_close": None}],
            [{"tx_hash": "0xdef", "is_open_or_close": 0}],
        )
        self.assertEqual(restored[0]["is_open_or_close"], 0)

    def test_cli_notice_before_json_is_ignored(self):
        obj = b.parse_output('[gmgn-cli] neutralized metadata\n{"activities": [], "next": null}')
        self.assertEqual(obj["activities"], [])

    def test_failed_resume_keeps_previous_complete_archive_eligible(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wallet = "wallet"
            (root / "eth_wallet.json").write_text(json.dumps({
                "wallet": wallet, "chain": "eth", "records": [{"tx_hash": "old"}]
            }))
            status_path = root / "eth_wallet.status.json"
            status_path.write_text(json.dumps({"status": "complete"}))
            b.write_failure_status("eth", wallet, b.BackfillError("429"), root)
            status = json.loads(status_path.read_text())
            self.assertEqual(status["status"], "complete")
            self.assertEqual(status["last_attempt_status"], "failed_or_incomplete")
            self.assertTrue((root / "eth_wallet.json").exists())

    def test_rate_limit_reset_time_is_parsed(self):
        reset = b.parse_rate_limit_reset(
            "HTTP 429: Rate limit resets at 2026-12-03 00:29:13 GMT+00:00"
        )
        self.assertEqual(reset.isoformat(), "2026-12-03T00:29:13+00:00")
        self.assertIsNone(b.parse_rate_limit_reset("HTTP 429 temporary ban"))

    def test_rate_limit_retries_same_saved_cursor_after_reset(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "eth_wallet.partial.json").write_text(json.dumps({
                "wallet": "wallet", "chain": "eth", "next_cursor": "cursor-2",
                "records": [{"tx_hash": "old", "chain": "eth", "timestamp": 1}],
            }))
            calls = []
            def runner(chain, wallet, limit, cursor):
                calls.append(cursor)
                if len(calls) == 1:
                    raise b.RateLimitError(
                        "HTTP 429", reset_at=datetime.now(timezone.utc) - timedelta(seconds=1)
                    )
                return {"activities": [{"tx_hash": "new", "timestamp": 2}], "next": None}
            with patch.object(b.time, "sleep") as sleep:
                result = b.fetch_chain("eth", "wallet", 100, out_dir=root, runner=runner)
            self.assertEqual(calls, ["cursor-2", "cursor-2"])
            sleep.assert_called_once()
            self.assertEqual(result["archive"], 2)
            self.assertFalse((root / "eth_wallet.partial.json").exists())

    def test_live_and_backfill_entries_are_combined_for_wallet_proof(self):
        now = int(datetime.now(timezone.utc).timestamp())
        wallet = "0x" + "a" * 40
        stored = [
            {"chain": "eth", "address": "0x" + "b" * 40, "symbol": "OLD",
             "side": "buy", "timestamp": 1000, "trade_timestamp": 1000,
             "price_usd": 1.0, "amount_usd": 100},
            {"chain": "eth", "address": "0x" + "b" * 40, "symbol": "OLD",
             "side": "sell", "timestamp": 2000, "trade_timestamp": 2000,
             "price_usd": 2.1, "amount_usd": 100},
        ]
        live = [{
            "side": "buy", "timestamp": now - 3600,
            "base_address": "0x" + "c" * 40,
            "base_token_symbol": "NEW", "price_usd": 1.0, "amount_usd": 100,
        }]
        with patch.object(gmgn, "token_kline", return_value=[{"time": now, "high": 2.2}]):
            profile = gmgn.analyze_wallet_activity(
                "eth", wallet, live, {}, now, stored_rows=stored
            )
        self.assertEqual(profile["opportunities"], 2)
        self.assertEqual(profile["successful_pre_pump_entries"], 2)
        self.assertIn("OFFLINE_BACKFILL", profile["evidence_source"])

    def test_completed_backfill_archive_is_loaded_by_wallet_analysis(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wallet = "0x" + "a" * 40
            archive = root / f"eth_{wallet}.json"
            archive.write_text(json.dumps({
                "wallet": wallet, "chain": "eth", "fetched_at": 1760000000,
                "records": [{
                    "tx_hash": "0xabc", "timestamp": 1759990000,
                    "token_address": "0x" + "b" * 40, "token": {"symbol": "TEST"},
                    "side": "buy", "amount_usd": 250, "price_usd": 0.5,
                    "is_open_or_close": 0,
                }],
            }))
            (root / f"eth_{wallet}.status.json").write_text(json.dumps({"status": "complete"}))
            with patch.object(gmgn, "HISTORY_FILE", root / "no-live-history.json"):
                history = gmgn.load_history(include_backfill=True, backfill_dir=root)
            rows = history[wallet]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["chain"], "eth")
            self.assertEqual(rows[0]["trade_timestamp"], 1759990000)
            self.assertEqual(rows[0]["symbol"], "TEST")
            self.assertEqual(rows[0]["is_open_or_close"], 0)

    def test_page_cap_keeps_checkpoint_and_does_not_replace_archive(self):
        def runner(chain, wallet, limit, cursor):
            return {"activities": [{"tx_hash": "new", "timestamp": 2}], "next": "cursor-next"}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            archive = root / "sol_wallet.json"
            archive.write_text(json.dumps({"wallet": "wallet", "chain": "sol", "records": [{"tx_hash": "old"}]}))
            with patch.object(b, "MAX_PAGES", 1):
                with self.assertRaises(b.BackfillError):
                    b.fetch_chain("sol", "wallet", 1, out_dir=root, runner=runner)
            self.assertEqual(json.loads(archive.read_text())["records"], [{"tx_hash": "old"}])
            checkpoint = json.loads((root / "sol_wallet.partial.json").read_text())
            self.assertEqual(checkpoint["next_cursor"], "cursor-next")

if __name__ == "__main__":
    unittest.main()
