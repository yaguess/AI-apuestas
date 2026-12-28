"""Offline tests for the markets, events, and sports DAZN Bet quotes are limited to."""

from __future__ import annotations

import base64
import gzip
import json
import unittest
from datetime import datetime, timezone

from scrap_providers.providers.daznbet import parser, scraper
from scrap_providers.providers.daznbet.errors import DaznbetParseError

OBSERVED = "2026-12-28T12:00:00+00:00"
LATER = datetime(2027, 1, 10, tzinfo=timezone.utc)
NAMES = {"HOME": "Málaga", "DRAW": "Empate", "AWAY": "Real B"}
PRICES = {"HOME": "2.5", "DRAW": "3.1", "AWAY": "2.9"}


def selection(side, **changes):
    entry = {"side": side, "name": NAMES[side], "status": "OFFERED", "tradestatus": "TRADABLE",
             "price": {"dec": PRICES[side]}}
    if side != "DRAW":
        entry["participantId"] = side
    return {**entry, **changes}


def market(kind="WINNER2D", period="FLGM", score="GL", *, name="1X2", sides=None, **changes):
    sides = sides or (["HOME", "DRAW", "AWAY"] if "2D" in kind else ["HOME", "AWAY"])
    return {"eventId": "BG-1", "name": name, "status": "OFFERED", "tradeStatus": "TRADABLE",
            "taxonomy": {"type": kind, "period": period, "scoreType": score},
            "selections": [[selection(side) for side in sides]], **changes}


def payload(*markets, competition="LaLiga", **changes):
    event = {
        "id": "BG-1", "sportId": "FBL", "competitionId": "C", "name": "Málaga v Real B",
        "status": "OFFERED", "tradeStatus": "TRADABLE",
        "participants": [[
            {"id": "HOME", "name": "Málaga", "participantTeamData": {"participantSide": 1}},
            {"id": "AWAY", "name": "Real B", "participantTeamData": {"participantSide": 2}},
        ]],
        "anticipated": {"startTime": "2026-12-28T23:30:00Z"}, "actual": {"startTime": None},
        **changes,
    }
    return json.dumps({"captured_at": OBSERVED, "competitions": {"C": {"name": competition}},
                       "events": {"BG-1": event},
                       "markets": {str(index): entry for index, entry in enumerate(markets)}})


def parse(*markets, **changes):
    return parser.parse_captured_events(
        payload(*markets, **changes), source_url=scraper.DEFAULT_URL, captured_at=LATER
    )


class DaznbetScopeTests(unittest.TestCase):
    def test_reads_a_result_with_its_local_kickoff_and_match_page(self):
        quotes = parse(market())
        self.assertEqual(
            [("home", "Málaga", "2.5"), ("draw", "X", "3.1"), ("away", "Real B", "2.9")],
            [(q.selection, q.selection_name, str(q.odds_decimal)) for q in quotes],
        )
        first = quotes[0]
        self.assertEqual(("football", "1X2", "LaLiga"), (first.sport, first.market, first.competition))
        self.assertEqual(("Mar 29 dic", "00:30"), (first.event_date_label, first.event_time_local))
        self.assertEqual(
            "https://www.daznbet.es/es-es/deportes/futbol/evento/malaga-v-real-b-bg-1",
            first.event_url,
        )

    def test_emits_one_market_of_each_kind(self):
        overtime = market("WINNER2", "FLGMPEN", name="Ganador")
        quotes = parse(overtime, market(), overtime, sportId="HKY")
        self.assertEqual(["moneyline"] * 2 + ["1X2"] * 3, [quote.market for quote in quotes])

    def test_rejects_markets_that_are_not_the_match_result(self):
        for other in (
            market("WINNER2D-S-D", sides=["HOME", "AWAY"]), market("WINNER2", "1SET", "GM"),
            market("MAP-WINNER2", "MAP", "MAP"), market("HANDICAP2"), market("WINNER2D", "1HLF"),
            market(score="CORNER"), market(score="180"),
            market("WINNER2", score="PT", name="Ganador del combate - Empate sin apuesta"),
        ):
            with self.subTest(market=other["taxonomy"]), self.assertRaises(DaznbetParseError):
                parse(other)

    def test_drops_markets_that_cannot_be_bet_on(self):
        suspended = [[selection("HOME"), selection("DRAW"), selection("AWAY", tradestatus="NONTRADABLE")]]
        unpriced = [[selection("HOME"), selection("DRAW"), selection("AWAY", price={"dec": "0"})]]
        for other in (market(tradeStatus="NONTRADABLE"), market(selections=suspended),
                      market(selections=unpriced)):
            with self.subTest(market=other), self.assertRaises(DaznbetParseError):
                parse(other)

    def test_drops_events_that_are_not_open_fixtures_in_scope(self):
        for changes in (
            {"anticipated": {"startTime": "2026-12-28T11:59:00Z"}},
            {"actual": {"startTime": "2026-12-28T11:59:00Z"}}, {"tradeStatus": "NONTRADABLE"},
            {"sportId": "F1"}, {"competition": "Baller League (2 x 15 min)"},
        ):
            with self.subTest(changes=changes), self.assertRaises(DaznbetParseError):
                parse(market(), **changes)

    def test_refuses_sides_that_contradict_the_participants(self):
        swapped = [[selection("HOME", participantId="AWAY"), selection("DRAW"),
                    selection("AWAY", participantId="HOME")]]
        with self.assertRaisesRegex(DaznbetParseError, "contradict"):
            parse(market(selections=swapped))

    def test_reads_plain_compressed_and_missing_service_answers(self):
        body = json.dumps([{"op": "add", "path": "", "value": {"id": "BG-1"}}])
        packed = base64.b64encode(gzip.compress(body.encode())).decode()
        for answer, expected in (
            ({"compressed": False, "body": body}, {"id": "BG-1"}),
            ({"compressed": True, "body": packed}, {"id": "BG-1"}),
            ({"compressed": False, "body": "{}"}, {}),
            ({"compressed": True, "body": "broken"}, None), (None, None),
        ):
            with self.subTest(answer=answer):
                self.assertEqual(expected, scraper._document_of(answer))


if __name__ == "__main__":
    unittest.main()
