"""Offline tests for Marca Apuestas as a site of the shared Playtech feed."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scrap_providers.common_functions.playtech import feed
from scrap_providers.common_functions.playtech.errors import SliceWithdrawn
from scrap_providers.providers.marcaapuestas import parser, scraper
from scrap_providers.providers.marcaapuestas.errors import (
    MarcaapuestasError,
    MarcaapuestasParseError,
    MarcaapuestasScrapeError,
)
from scrap_providers.providers.marcaapuestas.offline import parse_html_file

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
INDEX = {"repositoryId": 5, "fullIndex": 10, "baseIndex": 1, "partialIndex": 12,
         "upd2fullIndex": 12, "fullPartitions": 1, "updateToFullPartitions": 1}


def tables(*, sport="basketball", region="Estados Unidos", kind="H2HT",
           sides=(("{1}||P2|0|", 2540), ("{0}||P1|1|", 1540)), **event):
    """Build merged feed tables holding one match with one market."""
    texts = [sport, region, "NBA", "TOR Raptors", "NO Pelicans", *(code for code, _ in sides)]
    return {
        "Structure": {node: {"node_id": node, "parent_node_id": node - 1, "dictionary_id": node}
                      for node in (1, 2, 3)},
        "AdditionalValueKey": {0: {"key": "SPORT_ID"}},
        "AdditionalValue": {(1, 0): {"node_id": 1, "key_id": 0, "dictionary_id": 1}},
        "MarketType": {9: {"market_type": kind}},
        "Event": {50: {"node_id": 50, "parent_node_id": 3, "is_active": True, "is_displayed": True,
                       "start_date": int(NOW.timestamp()) + 3600,
                       "participant_home_dictionary_id": 4,
                       "participant_away_dictionary_id": 5} | event},
        "Market": {60: {"node_id": 60, "parent_node_id": 50, "market_type_id": 9,
                        "is_active": True, "is_displayed": True, "market_handicap": 0}},
        "Result": {70 + i: {"node_id": 70 + i, "parent_node_id": 60,
                            "dictionary_id": 6 + i, "odd_map_id": i} for i in range(len(sides))},
        "DictionaryEntry": {i: {"value": value} for i, value in enumerate(texts, 1)},
        "OddMap": {i: {"dec": price} for i, (_, price) in enumerate(sides)},
        "NodesInPlayDetail": {},
    }


def parse(merged):
    payload = json.dumps({"captured_at": NOW.isoformat(), "slices": []})
    target = "scrap_providers.common_functions.playtech.parser.merge_slices"
    with mock.patch(target, return_value=merged):
        return parser.parse_captured_events(
            payload, source_url=scraper.DEFAULT_URL, captured_at=NOW
        )


class MarcaapuestasScopeTests(unittest.TestCase):
    def test_home_is_the_side_code_not_the_first_shown(self):
        quotes = parse(tables())
        self.assertEqual(
            [("home", "TOR Raptors", "1.54"), ("away", "NO Pelicans", "2.54")],
            [(q.selection, q.selection_name, str(q.odds_decimal)) for q in quotes],
        )
        first = quotes[0]
        self.assertEqual(
            ("marcaapuestas", "basketball", "moneyline", "Estados Unidos - NBA", "14:00"),
            (first.provider, first.sport, first.market, first.competition, first.event_time_local),
        )

    def test_matches_carry_no_link_because_robots_exclude_them(self):
        self.assertEqual({None}, {quote.event_url for quote in parse(tables())})

    def test_video_games_are_not_the_real_sport(self):
        quotes = parse(tables(sport="esports", region="eBasketball"))
        self.assertEqual({"ebasket"}, {quote.sport for quote in quotes})

    def test_rejects_what_is_not_an_open_full_match_result(self):
        for case in (
            {"kind": "2DNB"}, {"kind": "FTPO"}, {"is_active": False},
            {"start_date": int(NOW.timestamp())}, {"sport": "horse_racing"},
            {"sides": (("{0}||P1|1|", 1540),)},
        ):
            with self.subTest(case=case), self.assertRaises(MarcaapuestasParseError):
                parse(tables(**case))

    def test_unusable_file_is_a_provider_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "capture.json"
            path.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(MarcaapuestasError, "not a Marca Apuestas feed"):
                parse_html_file(html_file=path, data_dir=Path(folder))


class MarcaapuestasFeedTests(unittest.TestCase):
    def capture(self, answers):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(feed, "_download", side_effect=answers) as download:
            path, _ = scraper.scrape_marcaapuestas(data_dir=Path(folder))
            return json.loads(path.read_text(encoding="utf-8")), download

    def test_capture_reads_only_the_marca_feed(self):
        def answer(_site, url, _timeout):
            return json.dumps(INDEX).encode() if url.endswith("getmeta") else url.encode()

        document, _ = self.capture(answer)
        root = "https://sportswidget-cdn.marcaapuestas.es/v2/getslice/5_"
        self.assertEqual(
            [f"{root}{name}_0.bin" for name in ("8_es_1", "2_es_10", "3_es_12")],
            [base64.b64decode(item).decode() for item in document["slices"]],
        )

    def test_feed_that_keeps_failing_is_a_scrape_error(self):
        def withdrawn(_site, url, _timeout):
            if url.endswith("getmeta"):
                return json.dumps(INDEX).encode()
            raise SliceWithdrawn(url)

        for answers in (withdrawn, lambda *_: b"<html>", lambda *_: b"{}"):
            with self.subTest(answers=answers), self.assertRaises(MarcaapuestasScrapeError):
                self.capture(answers)


if __name__ == "__main__":
    unittest.main()
