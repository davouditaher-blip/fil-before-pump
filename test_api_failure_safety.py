"""API transport failures must never produce a fallback paper entry."""
import unittest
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

    def test_invalid_json_propagates_and_next_request_can_recover(self):
        bad = self._response(b"{not-json")
        good = self._response(b'{"price":"123.45"}')
        with patch.object(scanner.session, "get", side_effect=[bad, good]):
            with self.assertRaises(requests.exceptions.JSONDecodeError):
                scanner.get_json("https://unit.test/futures/ticker")
            self.assertEqual(scanner.get_json("https://unit.test/futures/ticker")["price"], "123.45")


if __name__ == "__main__":
    unittest.main()
