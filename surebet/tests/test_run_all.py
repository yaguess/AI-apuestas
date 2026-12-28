"""Offline tests for the order and number of provider captures."""

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import run_all


class ParallelTests(unittest.TestCase):
    def test_at_most_four_run_and_slowest_starts_first(self):
        lock, started, running, peak = threading.Lock(), [], set(), []

        def capture(provider):
            with lock:
                started.append(provider)
                running.add(provider)
                peak.append(len(running))
            time.sleep(0.02)
            with lock:
                running.discard(provider)
            return provider, int(provider == "paf"), ""

        names = run_all.provider_names()
        with mock.patch("run_all.run_provider", capture), contextlib.redirect_stdout(io.StringIO()):
            failed = run_all.run_capture_stage(names, run_all.build_parser().parse_args([]).parallel)
        self.assertEqual(set(started[:4]), set(run_all.SLOWEST_PROVIDERS[:4]))
        self.assertEqual(sorted(started), names)
        self.assertEqual(max(peak), 4)
        self.assertEqual(failed, ["paf"])


class ProgressTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data_dir = Path(folder.name)
        (self.data_dir / "quotes").mkdir()

    def write(self, provider, home, away):
        lines = [
            json.dumps({
                "provider": provider, "sport": "tennis", "market": "moneyline",
                "home_team": "Ana", "away_team": "Eva", "selection": side,
                "odds_decimal": odds, "captured_at": datetime.now(timezone.utc).isoformat(),
            })
            for side, odds in (("home", home), ("away", away))
        ]
        path = self.data_dir / "quotes" / f"{provider}.jsonl"
        path.write_text("\n".join(lines), encoding="utf-8")

    def report(self, finished, telegram=True):
        output = io.StringIO()
        with mock.patch("run_all.send_blocks") as send, mock.patch("run_all.load_config"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            run_all.report_progress(self.data_dir, finished, 5, telegram)
        return [call.args[1] for call in send.call_args_list], output.getvalue()

    def test_every_scan_sends_current_opportunities(self):
        self.write("paf", "2.10", "1.70")
        self.write("codere", "1.70", "2.10")
        (self.data_dir / "quotes" / "betsson.jsonl").write_text('{"half', encoding="utf-8")
        for _ in range(2):
            sent, _ = self.report(["paf", "codere"])
            self.assertEqual(len(sent), 1)
            self.assertIn("2/5 sites", sent[0][0])
            self.assertIn("Ana v Eva", sent[0][1])
        self.assertEqual(self.report(["paf"])[0], [])
        self.assertEqual(self.report(["paf", "codere"], telegram=False)[0], [])

    def test_unreadable_quotes_do_not_stop_the_run(self):
        (self.data_dir / "quotes" / "paf.jsonl").write_text('{"half', encoding="utf-8")
        sent, output = self.report(["paf"])
        self.assertEqual(sent, [])
        self.assertIn("Partial arbitrage scan failed", output)

    def test_progress_follows_each_capture_except_the_last(self):
        seen = []
        with mock.patch("run_all.run_provider", lambda name: (name, 0, "")), \
                contextlib.redirect_stdout(io.StringIO()):
            run_all.run_providers(["a", "b", "c"], 1, seen.append)
        self.assertEqual([len(finished) for finished in seen], [1, 2])


if __name__ == "__main__":
    unittest.main()
