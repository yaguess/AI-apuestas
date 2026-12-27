"""Offline tests for the run summary and Telegram helpers."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scrap_providers.common_functions import telegram
from surebet.alert_message import build_run_summary

NOW = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)


def opportunity(roi: str, age_minutes: int) -> dict:
    return {
        "sport": "football", "home": "port vale", "away": "bristol rovers",
        "market": "1X2", "gross_roi": roi,
        "oldest_capture": (NOW - timedelta(minutes=age_minutes)).isoformat(),
        "best": {"home": ["2.28", "leovegas"], "draw": ["3.5", "winamax"],
                 "away": ["4.30", "interwetten"]},
    }


class SummaryTests(unittest.TestCase):
    def test_fresh_opportunity_has_no_warning(self):
        text = "\n".join(build_run_summary([opportunity("0.045", 5)], [], NOW))
        self.assertIn("4.50%", text)
        self.assertIn("draw: 3.50 @ winamax", text)
        self.assertNotIn("⚠️", text)

    def test_bets_and_their_real_return_are_shown(self):
        text = build_run_summary([opportunity("0.045", 5)], [], NOW)[1]
        self.assertIn("home: 2.28 @ leovegas → bet 45.8 €", text)
        self.assertIn("draw: 3.50 @ winamax → bet 29.9 €", text)
        self.assertIn("away: 4.30 @ interwetten → bet 24.3 €", text)
        self.assertIn("100 € returns at least 104.42 € (+4.42%)", text)

    def test_stale_odds_are_flagged(self):
        text = build_run_summary([opportunity("0.045", 1500)], [], NOW)[1]
        self.assertIn("25 h 0 min old, recheck", text)

    def test_empty_run_reports_failures(self):
        blocks = build_run_summary([], ["codere"], NOW)
        self.assertEqual(len(blocks), 1)
        self.assertIn("Opportunities: 0", blocks[0])
        self.assertIn("Failed: codere", blocks[0])


class TelegramTests(unittest.TestCase):
    def test_messages_respect_limit_and_keep_blocks(self):
        blocks = [str(i) * 1000 for i in range(9)]
        messages = telegram.pack_messages(blocks)
        self.assertTrue(all(len(m) <= telegram.MAX_MESSAGE_LENGTH for m in messages))
        self.assertEqual("\n\n".join(messages).split("\n\n"), blocks)

    def test_saving_chat_keeps_token(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text("TELEGRAM_BOT_TOKEN=1:abc\nTELEGRAM_CHAT_ID=\n", encoding="utf-8")
            telegram.save_chat_id(path, "42")
            self.assertEqual(
                telegram.read_env_file(path),
                {"TELEGRAM_BOT_TOKEN": "1:abc", "TELEGRAM_CHAT_ID": "42"},
            )

    def test_malformed_token_is_rejected_without_being_shown(self):
        with self.assertRaises(telegram.TelegramError) as caught:
            telegram.call_api("secret value", "getMe", {})
        self.assertNotIn("secret value", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
