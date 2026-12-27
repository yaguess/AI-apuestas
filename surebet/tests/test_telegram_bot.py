"""Offline tests for the recheck requested from Telegram."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import run_all
import telegram_bot
from scrap_providers.common_functions.run_lock import RunInProgressError, run_lock
from scrap_providers.common_functions.telegram import TelegramConfig
from surebet.opportunity_tracking import load_tracking

CONFIG = TelegramConfig("1:abc", "42")


def write_quotes(data_dir, provider, events, age_hours=0):
    captured = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
    path = data_dir / "quotes" / f"{provider}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for home, odds in events.items():
            for selection, price in zip(("home", "away"), odds):
                handle.write(json.dumps({
                    "provider": provider, "sport": "tennis", "home_team": home,
                    "away_team": "Rival", "market": "moneyline",
                    "selection": selection, "odds_decimal": price,
                    "captured_at": captured,
                }) + "\n")


class BotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.tracking = self.data / "tracking.json"
        self.sent = []
        for target in ("telegram_bot.send_blocks", "run_all.send_blocks"):
            patcher = mock.patch(target, lambda _, blocks: self.sent.append("\n".join(blocks)))
            patcher.start()
            self.addCleanup(patcher.stop)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def initial_run(self):
        write_quotes(self.data, "betfair", {"Stays": ("2.10", "1.5"), "Goes": ("2.10", "1.5"),
                                            "Unknown": ("2.10", "1.5"), "Huge": ("3.00", "1.5")}, 2)
        write_quotes(self.data, "bwin", {"Stays": ("1.5", "2.10"), "Goes": ("1.5", "2.10"),
                                         "Huge": ("1.5", "3.00")}, 2)
        write_quotes(self.data, "paf", {"Unknown": ("1.5", "2.10")}, 2)
        write_quotes(self.data, "winamax", {"Goes": ("1.5", "2.09")}, 2)
        arguments = ["run_all.py", "--skip-captures", "--data-dir", str(self.data),
                     "--tracking-file", str(self.tracking)]
        with mock.patch("sys.argv", arguments):
            self.assertEqual(run_all.main(), 0)

    def test_run_then_check(self):
        self.initial_run()
        self.assertIn("Opportunities: 3", self.sent[0])
        self.assertNotIn("Huge", self.sent[0])

        def capture(providers, parallel):
            self.assertEqual(providers, ["betfair", "bwin", "paf"])
            write_quotes(self.data, "betfair", {"Stays": ("2.08", "1.5"), "Goes": ("2.10", "1.5"),
                                                "Unknown": ("2.10", "1.5")})
            write_quotes(self.data, "bwin", {"Stays": ("1.5", "2.10"), "Goes": ("1.5", "1.60")})
            return ["paf"]

        with mock.patch("telegram_bot.run_capture_stage", capture):
            telegram_bot.check_and_reply(CONFIG, self.data, self.tracking)
        reply = self.sent[-1]
        self.assertIn("Still available: 1", reply)
        self.assertIn("home: 2.08 @ betfair", reply)
        # winamax's old 2.09 would keep "Goes" alive if stale odds were accepted.
        self.assertRegex(reply, r"No longer available:\n- Goes v Rival")
        self.assertRegex(reply, r"Couldn't verify \(site failed\):\n- Unknown v Rival")
        state = load_tracking(self.tracking)
        self.assertEqual(len(state["active"]), 2)
        self.assertEqual(len(state["incidents"]), 1)

    def test_check_is_refused_during_a_run(self):
        with run_lock(self.data), self.assertRaises(RunInProgressError):
            telegram_bot.check_and_reply(CONFIG, self.data, self.tracking)
        telegram_bot.check_and_reply(CONFIG, self.data, self.tracking)
        self.assertIn("no tracked opportunities", self.sent[-1])

    def test_only_recent_messages_from_linked_chat_are_accepted(self):
        def update(chat, date):
            return {"message": {"chat": {"id": chat}, "date": date, "text": "/check"}}

        self.assertEqual(telegram_bot.accepted_text(update(42, 100), "42", 100), "/check")
        self.assertIsNone(telegram_bot.accepted_text(update(7, 100), "42", 100))
        self.assertIsNone(telegram_bot.accepted_text(update(42, 99), "42", 100))


if __name__ == "__main__":
    unittest.main()
