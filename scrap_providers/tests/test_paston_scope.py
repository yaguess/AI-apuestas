"""Offline tests for Pastón captures and the Altenar platform rules behind them."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.common_functions.altenar.feed import detail_event_ids
from scrap_providers.providers.paston import parser
from scrap_providers.providers.paston.errors import PastonParseError

HOME, AWAY = 11, 22


def market(market_type, prices, *, sv=None, status=0, sides=(HOME, AWAY)):
    types = (1, 2, 3) if len(prices) == 3 else (1, 3)
    owner = {1: sides[0], 3: sides[1]}
    odds = [
        {"id": market_type * 10 + kind, "typeId": kind, "price": price, "oddStatus": status}
        | ({"competitorId": owner[kind]} if kind in owner else {})
        for kind, price in zip(types, prices)
    ]
    record = {"id": market_type, "typeId": market_type, "oddIds": [odd["id"] for odd in odds]}
    return (record | ({"sv": sv} if sv else {}), odds)


def listing(*markets, sport_type=1, start="2026-12-29T19:30:00Z", **event):
    return {
        "events": [{
            "id": 7, "sportId": 5, "champId": 3, "catId": 4, "status": 0, "startDate": start,
            "competitorIds": [HOME, AWAY], "marketIds": [record["id"] for record, _ in markets],
        } | event],
        "markets": [record for record, _ in markets],
        "odds": [odd for _, odds in markets for odd in odds],
        "competitors": [{"id": AWAY, "name": "Leeds"}, {"id": HOME, "name": "Hull"}],
        "champs": [{"id": 3, "name": "Premier League"}],
        "categories": [{"id": 4, "name": "Inglaterra"}],
        "sports": [{"id": 5, "typeId": sport_type, "name": "X"}],
    }


def details(*markets):
    return {
        "markets": [
            {"id": record["id"], "typeId": record["typeId"],
             "desktopOddIds": [[odd_id] for odd_id in record["oddIds"]]}
            for record, _ in markets
        ],
        "odds": [odd for _, odds in markets for odd in odds],
    }


def parse(document, pages=None):
    payload = {"captured_at": "2026-12-28T12:00:00+00:00", "menu": {},
               "events": {"5": document}, "details": pages or {}}
    return parser.parse_captured_events(
        json.dumps(payload), source_url="x", captured_at=datetime.now(timezone.utc)
    )


class PastonScopeTests(unittest.TestCase):
    def test_reads_a_football_result(self):
        quotes = parse(listing(market(1, (4.3334, 3.4, 1.8334))))
        self.assertEqual(
            [("home", "Hull", "4.33"), ("draw", "X", "3.40"), ("away", "Leeds", "1.83")],
            [(q.selection, q.selection_name, str(q.odds_decimal)) for q in quotes],
        )
        first = quotes[0]
        self.assertEqual(
            ("paston", "football", "1X2", "Hull v Leeds", "Inglaterra - Premier League",
             "Mar 29 dic", "20:30",
             "https://www.paston.es/apuestas-deportivas?ar=/event/7"),
            (first.provider, first.sport, first.market, first.event_name, first.competition,
             first.event_date_label, first.event_time_local, first.event_url),
        )

    def test_keeps_every_full_match_winner(self):
        for market_type in (186, 219, 251, 340, 406, 30001):
            with self.subTest(market_type=market_type):
                quotes = parse(listing(market(market_type, (1.5, 2.5))))
                self.assertEqual(["moneyline"] * 2, [q.market for q in quotes])

    def test_accepts_a_specifier_that_only_counts_outcomes(self):
        self.assertEqual(3, len(parse(listing(market(1, (2, 3, 4), sv="way:three|three")))))

    def test_rejects_unusable_markets(self):
        for name, document in {
            "draw no bet": listing(market(11, (1.5, 2.5))),
            "most 180s": listing(market(381, (1.5, 9, 2.5))),
            "lined": listing(market(186, (1.5, 2.5), sv="1")),
            "suspended": listing(market(1, (1.5, 3, 2.5), status=7)),
            "unpriced": listing(market(1, (1.5, 0.0, 2.5))),
            "no draw": listing(market(1, (1.5, 2.5))),
            "swapped sides": listing(market(186, (1.5, 2.5), sides=(AWAY, HOME))),
        }.items():
            with self.subTest(name), self.assertRaises(PastonParseError):
                parse(document)

    def test_rejects_events_out_of_scope(self):
        prices = market(1, (2, 3, 4))
        for name, document in {
            "started": listing(prices, start="2026-12-28T11:59:00Z"),
            "live": listing(prices, status=1),
            "one participant": listing(prices, competitorIds=[HOME]),
            "fast football": listing(prices, sport_type=95),
            "electronic hockey": listing(prices, sport_type=319),
            "motorsport": listing(prices, sport_type=7),
        }.items():
            with self.subTest(name), self.assertRaises(PastonParseError):
                parse(document)

    def test_match_page_adds_the_result_the_list_leaves_out(self):
        document = listing(market(406, (1.6061, 2.1)), sport_type=16)
        page = details(market(406, (1.7, 2.0)), market(1, (1.9524, 4.3, 2.8)))
        quotes = parse(document, {"7": page})
        self.assertEqual(
            [("moneyline", "1.70"), ("moneyline", "2.00"),
             ("1X2", "1.95"), ("1X2", "4.30"), ("1X2", "2.80")],
            [(q.market, str(q.odds_decimal)) for q in quotes],
        )

    def test_match_page_replaces_a_price_suspended_since(self):
        document = listing(market(406, (1.6, 2.1)), sport_type=16)
        with self.assertRaises(PastonParseError):
            parse(document, {"7": details(market(406, (1.6, 2.1), status=7))})

    def test_reads_match_pages_only_where_a_result_may_be_missing(self):
        self.assertEqual([], list(detail_event_ids(listing(market(1, (2, 3, 4))))))
        self.assertEqual([7], list(detail_event_ids(listing(market(16, (2, 3))))))
        self.assertEqual(
            [7], list(detail_event_ids(listing(market(406, (2, 3)), sport_type=16)))
        )

    def test_reads_basketball_match_pages(self):
        document = listing(market(219, (1.5, 2.5)), sport_type=12)
        extra = parser.SITE.extra_detail_sport_types
        self.assertEqual([7], list(detail_event_ids(document, extra)))
        self.assertEqual([], list(detail_event_ids(document)))
        page = details(market(219, (1.5, 2.5)), market(1, (1.6, 13, 2.7)))
        self.assertEqual(
            [("moneyline", 2), ("1X2", 3)],
            [(kind, sum(q.market == kind for q in parse(document, {"7": page})))
             for kind in ("moneyline", "1X2")],
        )

    def test_reports_a_malformed_capture(self):
        for payload in ("not json", "[]", "{}", '{"captured_at": "x"}'):
            with self.subTest(payload), self.assertRaises(PastonParseError):
                parser.parse_captured_events(
                    payload, source_url="x", captured_at=datetime.now(timezone.utc)
                )


if __name__ == "__main__":
    unittest.main()
