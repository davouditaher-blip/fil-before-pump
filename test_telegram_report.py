import unittest

from scanner import candidate_status, format_coin, split_telegram_message


class TelegramReportTests(unittest.TestCase):
    def candidate(self):
        return {
            "name": "Sky", "symbol": "SKY", "rank": 42,
            "ch24": 2.4, "ch7": 8.1, "vol_changes": {"1d": 25, "2d": 10, "3d": None, "7d": 40, "14d": 75},
            "pre_pump_score": 79, "pre_pump_state": "PRE_PUMP_STRONG",
            "pre_pump_coverage_pct": 100,
            "pre_pump_components": {
                "wallet": 20, "volume_flow": 22, "futures": 8,
                "accumulation": 12, "fundamentals": 7,
            },
            "pre_pump_evidence": {"wallet": {"available": True}},
            "wallet_evidence_available": True,
            "wallet_unique_active_count": 4,
            "wallet_unique_shared_count": 3,
            "wallet_unique_proven_count": 0,
            "wallet_longterm_proven_count": 2,
            "wallet_exit_pressure": None,
            "wallet_calibration_status": "UNAVAILABLE",
            "reasons": ["افزایش حجم", "ردپای تاریخی"],
            "gmgn": {},
        }

    def test_report_distinguishes_current_and_historical_wallet_evidence(self):
        report = format_coin(self.candidate())
        self.assertIn("داده خرید منطبق از GMGN موجود نیست", report)
        self.assertIn("سابقه است، نه اثبات خرید فعلی", report)
        self.assertIn("امتیاز الگوریتم", report)
        self.assertIn("موقعیت قیمت/حجم", report)
        self.assertIn("درصد احتمال سود", report)
        self.assertIn("۷روز +40.00%", report)
        self.assertIn("۱۴روز +75.00%", report)

    def test_current_gmgn_buy_amount_is_visible(self):
        candidate = self.candidate()
        candidate["gmgn"] = {"wallets": [{"wallet": "0xabc"}], "buy_count": 2, "buy_usd": 3456.7}
        report = format_coin(candidate)
        self.assertIn("2 ولت / 2 خرید / 3,457 دلار", report)

    def test_missing_wallet_fields_are_unknown_not_zero(self):
        candidate = self.candidate()
        candidate.pop("wallet_unique_active_count")
        report = format_coin(candidate)
        self.assertIn("ولت فعال یکتا: نامشخص", report)

    def test_unobserved_wallet_sources_are_unknown_not_zero(self):
        candidate = self.candidate()
        candidate["wallet_evidence_available"] = False
        candidate["wallet_unique_active_count"] = 0
        candidate["wallet_unique_shared_count"] = 0
        candidate["wallet_unique_proven_count"] = 0
        candidate["wallet_exit_pressure"] = 0.0
        report = format_coin(candidate)
        self.assertIn("ولت فعال یکتا: نامشخص", report)
        self.assertIn("فشار خروج: نامشخص", report)

    def test_late_move_overrides_early_candidate_label(self):
        candidate = self.candidate()
        candidate["pre_pump_state"] = "LATE_MOVE"
        self.assertIn("حرکت انجام شده", candidate_status(candidate))

    def test_message_split_keeps_candidate_paragraphs_together(self):
        first = "candidate one\n" + ("detail\n" * 8)
        second = "candidate two\n" + ("detail\n" * 8)
        message = first + "\n\n" + second
        chunks = split_telegram_message(message, limit=100)
        self.assertEqual("".join(chunks), message)
        self.assertTrue(all(len(chunk) <= 100 for chunk in chunks))
        self.assertTrue(any(first in chunk for chunk in chunks))
        self.assertTrue(any(second in chunk for chunk in chunks))

    def test_message_split_preserves_complete_lines(self):
        message = "header\n" + ("candidate block\n" * 1000)
        chunks = split_telegram_message(message, limit=120)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), message)
        self.assertTrue(all(len(chunk) <= 120 for chunk in chunks))

    def test_long_single_line_has_safe_fallback(self):
        message = "x" * 250
        chunks = split_telegram_message(message, limit=100)
        self.assertEqual("".join(chunks), message)
        self.assertTrue(all(len(chunk) <= 100 for chunk in chunks))


if __name__ == "__main__":
    unittest.main()
