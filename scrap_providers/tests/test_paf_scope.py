"""Offline tests for the markets and sports PAF quotes are limited to."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.paf.errors import PafParseError
from scrap_providers.providers.paf.parser import parse_captured_events


def offer(name, odds, *, lifetime=None, label=""):
    """Build a match offer; three prices make it a 1X2 and two a moneyline."""
    types = ("OT_ONE", "OT_CROSS", "OT_TWO") if len(odds) == 3 else ("OT_ONE", "OT_TWO")
    names = {"OT_ONE": "1", "OT_CROSS": "X", "OT_TWO": "2"}
    criterion = {"englishLabel": name, "label": label}
    if lifetime:
        criterion["lifetime"] = lifetime
    return {
        "criterion": criterion,
        "betOfferType": {"id": 2},
        "outcomes": [
            {"type": kind, "label": names[kind], "odds": price, "status": "OPEN"}
            for kind, price in zip(types, odds, strict=True)
        ],
    }


def entry(offers, *, sport="football", home="A", away="B"):
    """Build one listing entry of a match that has not started."""
    return {
        "event": {
            "homeName": home,
            "awayName": away,
            "state": "NOT_STARTED",
            "path": [{"name": sport, "termKey": sport}, {"name": "Liga", "termKey": "liga"}],
        },
        "betOffers": offers,
    }


def parse(*entries):
    """Parse a capture holding the given entries."""
    return parse_captured_events(
        json.dumps({"sports": {"hub": list(entries)}}),
        source_url="https://www.paf.es/apuestas",
        captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


def prices(quotes):
    """Reduce quotes to their market, selection, and price."""
    return [(q.market, q.selection, str(q.odds_decimal)) for q in quotes]


RESULT = offer("Full Time", (2000, 3000, 4000), lifetime="FULL_TIME")
RESULT_PRICES = [("1X2", "home", "2"), ("1X2", "draw", "3"), ("1X2", "away", "4")]


class PafScopeTests(unittest.TestCase):
    def test_other_match_offers_never_replace_the_result(self):
        others = [
            offer("Half Time", (2100, 2200, 2300), lifetime="FIRST_HALF"),
            offer("1st Half", (2100, 2200, 2300)),
            offer("Draw No Bet", (1500, 2500), lifetime="FULL_TIME"),
            offer("To Qualify", (1500, 2500)),
            offer("Series Winner", (2100, 2200, 2300)),
            offer("", (1500, 2500), label="Ganador del 1.er set"),
            offer("", (1500, 2500)),
        ]
        for other in others:
            with self.subTest(other=other["criterion"]):
                self.assertEqual(RESULT_PRICES, prices(parse(entry([other, RESULT]))))

    def test_full_match_names_are_kept(self):
        names = [
            ("Match Odds", "Cuotas del partido", None),
            ("Bout Odds", "Cuotas del combate", None),
            ("Tie Winner", "Ganador del encuentro", None),
            ("Regular Time", "Tiempo reglamentario", None),
            ("Moneyline - Including Overtime", "Ganador - Prórroga incluida",
             "FULL_TIME_OVERTIME"),
        ]
        for name, label, lifetime in names:
            with self.subTest(name=name):
                market = offer(name, (1500, 2500), lifetime=lifetime, label=label)
                self.assertEqual(2, len(parse(entry([market], sport="tennis"))))

    def test_both_markets_are_emitted_once(self):
        moneyline = offer("Moneyline - Including Overtime", (1500, 2500),
                          lifetime="FULL_TIME_OVERTIME")
        repeated = offer("Match Odds", (1600, 2600))
        quotes = parse(entry([RESULT, moneyline, repeated], sport="ice_hockey"))
        self.assertEqual(
            RESULT_PRICES + [("moneyline", "home", "1.5"), ("moneyline", "away", "2.5")],
            prices(quotes),
        )

    def test_sports_out_of_scope_are_dropped(self):
        for sport in ("cycling", "formula_1", "motorsports", "sailing",
                      "winter_sports", "olympic_games", "politics"):
            with self.subTest(sport=sport):
                other = entry([RESULT], sport=sport, home="C", away="D")
                quotes = parse(other, entry([RESULT]))
                self.assertEqual({"football"}, {quote.sport for quote in quotes})
                with self.assertRaises(PafParseError):
                    parse(other)

    def test_sports_in_scope_are_kept(self):
        for sport, expected in (("ufc_mma", "mma"), ("rugby_league", "rugby_league"),
                                ("gaelic_sports", "gaelic_games"),
                                ("beach_volleyball", "beach_volleyball")):
            with self.subTest(sport=sport):
                quotes = parse(entry([RESULT], sport=sport))
                self.assertEqual({expected}, {quote.sport for quote in quotes})


if __name__ == "__main__":
    unittest.main()
