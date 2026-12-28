"""Offline tests for the league, kickoff, and links shown with an opportunity."""

import unittest
from datetime import datetime

from surebet.alert_message import build_run_summary
from surebet.event_details import event_lines, kickoff_iso
from surebet.find_arbitrage import find_opportunities, json_opportunity

CAPTURED = datetime(2026, 12, 27, 19, 0)


def site(provider: str, kickoff: str | None, league: str = "") -> dict:
    return {"provider": provider, "league": league, "kickoff": kickoff}


class KickoffTests(unittest.TestCase):
    def test_every_site_format_is_understood(self):
        cases = {
            ("Hoy", "21:00"): "2026-12-27T21:00",
            ("Esta noche", "21:00"): "2026-12-27T21:00",
            ("Mañana", "9:45"): "2026-12-28T09:45",
            ("Dom 27 dic", "20:00"): "2026-12-27T20:00",
            ("Miã© 30 dic", "06:50"): "2026-12-30T06:50",
            ("9 Ene", "21:30"): "2027-01-09T21:30",
            ("03 ene", None): "2027-01-03",
            ("24.12.2026", "03:00"): "2026-12-24T03:00",
            ("Comienza en 58 min", None): "2026-12-27T19:58",
            ("Pronto", "20:00"): None,
            ("31 feb", "20:00"): None,
            (None, None): None,
        }
        for (label, clock), expected in cases.items():
            with self.subTest(label=label):
                self.assertEqual(kickoff_iso(label, clock, CAPTURED), expected)


class EventLineTests(unittest.TestCase):
    def test_fullest_league_and_kickoff_are_shown(self):
        sites = [site("luckia", "2027-01-03", "LaLiga"),
                 site("paf", "2027-01-03T16:15", "España LaLiga")]
        self.assertEqual(event_lines(sites), ["🏆 España LaLiga", "🕒 03/01 16:15"])

    def test_different_kickoffs_are_flagged(self):
        sites = [site("olybet", "2026-12-30T09:40", "A-League"),
                 site("interwetten", "2026-12-30T06:50", "A League Mujer")]
        text = "\n".join(event_lines(sites))
        self.assertIn("may not be the same match", text)
        self.assertIn("interwetten: 30/12 06:50, A League Mujer", text)

    def test_different_dates_without_times_are_flagged(self):
        sites = [site("luckia", "2027-01-03"), site("paf", "2027-01-10T16:15")]
        self.assertIn("⚠️", event_lines(sites)[0])

    def test_small_difference_is_accepted(self):
        sites = [site("paf", "2026-12-28T13:30"), site("olybet", "2026-12-28T13:45")]
        self.assertEqual(len(event_lines(sites)), 1)

    def test_unknown_details_add_nothing(self):
        self.assertEqual(event_lines([]), [])
        self.assertEqual(event_lines([site("paf", None)]), [])


class AlertTests(unittest.TestCase):
    def test_details_and_links_reach_the_message(self):
        base = {"sport": "tennis", "home_team": "one", "away_team": "two",
                "market": "moneyline", "competition": "ATP", "event_date_label": "Hoy",
                "event_time_local": "21:00", "captured_at": "2026-12-27T14:00:00+00:00"}
        quotes = [
            {**base, "selection": "home", "odds_decimal": "2.1", "provider": "olybet",
             "source_url": "https://o.test", "event_url": "https://o.test/match"},
            {**base, "selection": "away", "odds_decimal": "2.1", "provider": "paf",
             "source_url": "https://p.test"},
        ]
        found = [json_opportunity(item) for item in find_opportunities(quotes)]
        text = build_run_summary(found, [], datetime.now().astimezone())[1]
        self.assertIn("🏆 ATP\n🕒 27/12 21:00", text)
        self.assertIn("bet 50.0 €\n    Match page: https://o.test/match", text)
        self.assertIn("Site page (find the match there): https://p.test", text)

    def test_missing_capture_time_does_not_fail(self):
        quotes = [
            {"sport": "tennis", "home_team": "one", "away_team": "two", "market": "moneyline",
             "selection": selection, "odds_decimal": "2.1", "provider": provider,
             "event_date_label": "Hoy", "event_time_local": "21:00"}
            for selection, provider in (("home", "paf"), ("away", "olybet"))
        ]
        self.assertEqual(find_opportunities(quotes)[0]["sites"][0]["kickoff"], None)


if __name__ == "__main__":
    unittest.main()
