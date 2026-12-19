"""API transport failures must never produce a fallback paper entry."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import requests

import scanner
import paper_trading


class ApiFailureSafetyTests(unittest.TestCase):
    def _response(self, payload, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = payload
        response.url = "https://unit.test/futures/ticker"
        return response

    def test_timeout_and_connection_error_propagate(self):
        for error in (requests.Timeout("timeout"), requests.ConnectionError("offline")):
            with self.subTest(error=type(error).__name__):
                with patch.object(scanner.session, "get", side_effect=error):
                    with self.assertRaises(type(error)):
                        scanner.get_json("https://unit.test/futures/ticker", timeout=1)

    def test_rate_limit_is_not_treated_as_a_valid_price(self):
        response = self._response(b'{"code":-1003,"msg":"too many requests"}', 429)
        with patch.object(scanner.session, "get", return_value=response):
            with self.assertRaises(requests.HTTPError):
                scanner.get_json("https://unit.test/futures/ticker")
        blocked = paper_trading._fresh_price_map({})
        self.assertEqual(blocked, {})

    def test_ticker_timestamp_is_captured_per_venue_response(self):
        base = datetime(2026, 12, 17, tzinfo=timezone.utc)

        class Clock:
            calls = 0

            @classmethod
            def now(cls, tz=None):
                cls.calls += 1
                return base + timedelta(seconds=cls.calls * 100)

        def fake_get_json(url, *args, **kwargs):
            if "/ticker/24hr" in url:
                return [{"symbol": "BTCUSDT", "quoteVolume": "10", "lastPrice": "100", "priceChangePercent": "1"}]
            if "/premiumIndex" in url:
                return []
            if "/v5/market/tickers" in url:
                return {"result": {"list": [{"symbol": "BTCUSDT", "turnover24h": "20", "lastPrice": "101", "price24hPcnt": "0.02"}]}}
            if "/futures/usdt/tickers" in url:
                return []
            raise AssertionError(url)

        with patch.object(scanner, "datetime", Clock), patch.object(scanner, "get_json", side_effect=fake_get_json):
            tickers = scanner.futures_tickers()
        expected = (base + timedelta(seconds=200)).isoformat()
        self.assertEqual(tickers["BTCUSDT"]["source"], "Bybit Futures")
        self.assertEqual(tickers["BTCUSDT"]["observed_at"], expected)

    def test_invalid_json_propagates_and_next_request_can_recover(self):
        bad = self._response(b"{not-json")
        good = self._response(b'{"price":"123.45"}')
        with patch.object(scanner.session, "get", side_effect=[bad, good]):
            with self.assertRaises(requests.exceptions.JSONDecodeError):
                scanner.get_json("https://unit.test/futures/ticker")
            self.assertEqual(scanner.get_json("https://unit.test/futures/ticker")["price"], "123.45")


if __name__ == "__main__":
    unittest.main()
