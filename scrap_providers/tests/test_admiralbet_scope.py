"""Offline tests for AdmiralBet captures; platform rules are tested with Jokerbet."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.admiralbet import parser
from scrap_providers.providers.admiralbet.errors import (
    AdmiralbetError,
    AdmiralbetParseError,
    AdmiralbetScrapeError,
)

HOME, AWAY = 11, 22


def odds(market_type, *prices, status=0):
    types = (1, 2, 3) if len(prices) == 3 else (1, 3)
    owner = {1: {"competitorId": HOME}, 3: {"competitorId": AWAY}}
    return [
        {"id": market_type * 10 + kind, "typeId": kind, "price": price, "oddStatus": status}
        | owner.get(kind, {})
        for kind, price in zip(types, prices)
    ]


def parse(market_type, prices, *, sport_type, page=None, **event):
    listed = odds(market_type, *prices)
    document = {
        "events": [{"id": 18450277, "sportId": 1, "champId": 3, "catId": 4, "status": 0,
                    "startDate": "2026-12-29T00:00:00Z", "competitorIds": [HOME, AWAY],
                    "marketIds": [9]} | event],
        "markets": [{"id": 9, "typeId": market_type, "oddIds": [odd["id"] for odd in listed]}],
        "odds": listed,
        "competitors": [{"id": AWAY, "name": "DET Red Wings"}, {"id": HOME, "name": "BUF Sabres"}],
        "champs": [{"id": 3, "name": "NHL"}],
        "categories": [{"id": 4, "name": "Estados Unidos"}],
        "sports": [{"id": 1, "typeId": sport_type, "name": "X"}],
    }
    details = {"18450277": page} if page else {}
    payload = {"captured_at": "2026-12-28T12:00:00+00:00", "events": {"1": document},
               "details": details}
    return parser.parse_captured_events(
        json.dumps(payload), source_url="x", captured_at=datetime.now(timezone.utc)
    )


class AdmiralbetScopeTests(unittest.TestCase):
    def test_quotes_carry_the_site_identity_and_match_page(self):
        quotes = parse(406, (1.7143, 2.05), sport_type=16)
        first = quotes[0]
        self.assertEqual(
            ("admiralbet", "ice_hockey", "moneyline", "BUF Sabres", "DET Red Wings",
             "Mar 29 dic", "01:00",
             "https://www.admiralbet.es/es/apuestas#/event/18450277"),
            (first.provider, first.sport, first.market, first.home_team, first.away_team,
             first.event_date_label, first.event_time_local, first.event_url),
        )
        self.assertEqual(["1.71", "2.05"], [str(quote.odds_decimal) for quote in quotes])

    def test_match_page_adds_the_three_way_result(self):
        page = {
            "markets": [
                {"id": kind, "typeId": kind, "desktopOddIds": [[odd["id"]] for odd in prices]}
                for kind, prices in ((406, odds(406, 1.7, 2.0)), (1, odds(1, 2, 4.25, 2.9)))
            ],
            "odds": odds(406, 1.7, 2.0) + odds(1, 2, 4.25, 2.9),
        }
        quotes = parse(406, (1.6, 2.2), sport_type=16, page=page)
        self.assertEqual({"moneyline": 2, "1X2": 3},
                         {kind: sum(q.market == kind for q in quotes) for kind in ("moneyline", "1X2")})
        self.assertNotIn("1.60", [str(quote.odds_decimal) for quote in quotes])

    def test_drops_started_matches_and_unsupported_markets(self):
        for name, arguments in {
            "started": dict(market_type=1, prices=(2, 3, 4), startDate="2026-12-28T11:00:00Z"),
            "draw no bet": dict(market_type=11, prices=(1.5, 2.5)),
        }.items():
            with self.subTest(name), self.assertRaises(AdmiralbetParseError):
                parse(**arguments, sport_type=1)

    def test_live_failures_are_reported_by_the_command_line(self):
        self.assertTrue(issubclass(AdmiralbetScrapeError, AdmiralbetError))
        self.assertIs(AdmiralbetScrapeError, parser.SITE.scrape_error)


if __name__ == "__main__":
    unittest.main()
