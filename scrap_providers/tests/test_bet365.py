from __future__ import annotations

import csv
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from scrap_providers.providers.bet365.errors import Bet365ParseError
from scrap_providers.providers.bet365.parser import MARKET_1X2, parse_homepage_markets
from scrap_providers.providers.bet365.storage import append_quotes
from scrap_providers.common_functions.constants import FORMAT_CSV, FORMAT_JSONL
from scrap_providers.common_functions.models import Quote
from scrap_providers.common_functions.storage import quote_file_path, raw_capture_path

# What: Captured Bet365 HTML fixture path.
# Use case: Parser and storage tests exercise the same representative capture.
# Format: Workspace-relative Path derived from the test module.
FIXTURE = Path(__file__).parent / "fixtures" / "bet365_home.html"

# What: Fixed UTC capture timestamp for tests.
# Use case: Storage layout assertions remain deterministic.
# Format: UTC datetime with microseconds omitted.
CAPTURED_AT = datetime(2026, 12, 17, 16, 21, 43, tzinfo=timezone.utc)


def parse_fixture() -> list[Quote]:
    return parse_homepage_markets(
        FIXTURE.read_text(encoding="utf-8"),
        source_url="https://www.bet365.es/#/HO/",
        captured_at=CAPTURED_AT,
        raw_file="raw/bet365/test.html",
    )


class Bet365ParserTests(unittest.TestCase):
    def test_extracts_one_quote_per_selection(self) -> None:
        quotes = parse_fixture()
        self.assertEqual(len(quotes), 6)
        self.assertEqual(quotes[0].competition, "Copa del Rey")
        self.assertEqual(quotes[0].event_name, "Cádiz v Sporting de Gijón")
        self.assertEqual(quotes[0].event_date_label, "Jue 17 dic")
        self.assertEqual(quotes[0].event_time_local, "19:00")
        self.assertEqual(quotes[0].odds_decimal, Decimal("2.62"))
        self.assertEqual(quotes[0].market, MARKET_1X2)
        self.assertEqual([q.selection for q in quotes[:3]], ["home", "draw", "away"])
        self.assertEqual([q.selection_name for q in quotes[:3]], ["Cádiz", "X", "Sporting de Gijón"])
        self.assertEqual(len({q.event_name for q in quotes}), 2)

    def test_json_types_and_utc_timestamp(self) -> None:
        record = parse_fixture()[0].to_dict()
        self.assertEqual(record["odds_decimal"], "2.62")
        self.assertEqual(record["captured_at"], "2026-12-17T16:21:43Z")
        self.assertEqual(record["market"], "1X2")
        self.assertNotIn("schema_version", record)
        self.assertNotIn("event_id", record)
        json.dumps(record)

    def test_rejects_page_without_quotes(self) -> None:
        with self.assertRaisesRegex(Bet365ParseError, "No result-market quotes"):
            parse_homepage_markets(
                "<html><body>Unavailable</body></html>",
                source_url="https://www.bet365.es/",
                captured_at=CAPTURED_AT,
            )

    def test_rejects_partial_or_malformed_event(self) -> None:
        html = FIXTURE.read_text(encoding="utf-8").replace('data-content="3.20"', 'data-content="bad"')
        with self.assertRaisesRegex(Bet365ParseError, "Refusing partial extraction"):
            parse_homepage_markets(
                html,
                source_url="https://www.bet365.es/",
                captured_at=CAPTURED_AT,
            )


class Bet365StorageTests(unittest.TestCase):
    def test_uses_single_provider_files_without_date_directories(self) -> None:
        data_dir = Path("unused")
        raw_path = raw_capture_path(data_dir, "bet365", CAPTURED_AT)
        quote_path = quote_file_path(data_dir, "bet365", CAPTURED_AT, FORMAT_JSONL)
        self.assertEqual(raw_path, data_dir / "raw" / "bet365.html")
        self.assertEqual(quote_path, data_dir / "quotes" / "bet365.jsonl")

    def test_replaces_jsonl_and_csv(self) -> None:
        quotes = parse_fixture()
        with TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            jsonl_path = append_quotes(data_dir, quotes, CAPTURED_AT, FORMAT_JSONL)
            append_quotes(data_dir, quotes[:1], CAPTURED_AT, FORMAT_JSONL)
            lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["selection"], "home")

            csv_path = append_quotes(data_dir, quotes, CAPTURED_AT, FORMAT_CSV)
            append_quotes(data_dir, quotes[:1], CAPTURED_AT, FORMAT_CSV)
            with csv_path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["odds_decimal"], "2.62")


if __name__ == "__main__":
    unittest.main()
