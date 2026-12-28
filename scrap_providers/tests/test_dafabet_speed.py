"""Offline tests for the Dafabet walk inside one running application."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from scrap_providers.providers.dafabet import scraper

LINK = "https://www.dafabet.es/es/sports/{}"


def answer(sport_id, events, ok=True):
    url = f"{scraper.EVENTS_PATH}?{scraper.PRE_MATCH_MARKER}&eventPathIds={sport_id}&page=1"
    return mock.Mock(url=url, ok=ok, **{"text.return_value": json.dumps(events)})


class FakeSite:
    """Page whose app answers a followed link, a full load, or neither."""

    def __init__(self, payloads, in_app=(), on_load=()):
        self.listener = scraper._record_events_payloads(payloads)
        self.in_app, self.on_load = dict(in_app), dict(on_load)
        self.due, self.loads = [], []

    def evaluate(self, _script, link):
        self.due += self.in_app.get(link, [])
        return True

    def goto(self, link, **_options):
        self.loads.append(link)
        self.due += self.on_load.get(link, [])

    def wait_for_timeout(self, _milliseconds):
        if self.due:
            self.listener(self.due.pop(0))


class DafabetWalkTests(unittest.TestCase):
    def walk(self, sport_ids, payloads=None, **answers):
        payloads = {} if payloads is None else payloads
        site = FakeSite(payloads, **answers)
        links = [(sport_id, LINK.format(sport_id)) for sport_id in sport_ids]
        return scraper._collect_sports(site, links, 1, payloads), site.loads

    def test_sports_are_read_without_loading_again(self):
        sports, loads = self.walk(
            ["1", "2"],
            in_app={LINK.format(1): [answer("1", ["a"])], LINK.format(2): [answer("2", ["b"])]},
        )
        self.assertEqual((sports, loads), ({"1": ["a"], "2": ["b"]}, []))

    def test_prices_of_the_landing_page_are_used(self):
        self.assertEqual(self.walk(["1"], {"1": '["a"]'}), ({"1": ["a"]}, []))

    def test_an_unanswered_sport_is_loaded_in_full(self):
        sports, loads = self.walk(["1"], on_load={LINK.format(1): [answer("1", ["a"])]})
        self.assertEqual((sports, loads), ({"1": ["a"]}, [LINK.format(1)]))

    def test_a_refused_request_is_loaded_in_full(self):
        sports, loads = self.walk(
            ["1"],
            in_app={LINK.format(1): [answer("1", [], ok=False)]},
            on_load={LINK.format(1): [answer("1", ["a"])]},
        )
        self.assertEqual((sports, loads), ({"1": ["a"]}, [LINK.format(1)]))

    def test_late_prices_stay_with_their_own_sport(self):
        late = [answer("1", ["a"]), answer("2", ["b"])]
        sports, _ = self.walk(["1", "2"], in_app={LINK.format(2): late})
        self.assertEqual(sports, {"1": ["a"], "2": ["b"]})

    def test_a_sport_id_is_matched_whole(self):
        payloads = {}
        scraper._record_events_payloads(payloads)(answer("2400", ["a"]))
        self.assertEqual(payloads, {"2400": '["a"]'})


class DafabetLandingTests(unittest.TestCase):
    def test_waits_for_settled_links_and_prices(self):
        payloads, polls = {}, iter(range(1, 100))
        page = mock.Mock()

        def wait(_):
            if next(polls) == 9:
                payloads["240"] = "[]"

        page.wait_for_timeout.side_effect = wait
        page.locator.return_value.evaluate_all.side_effect = [[], [LINK.format("1-AMFB")]] + [
            [LINK.format("1-AMFB"), LINK.format("240-FOOT")]
        ] * 50
        links = scraper._open_landing(page, "url", 1, payloads)
        self.assertEqual([sport_id for sport_id, _ in links], ["1", "240"])
        self.assertEqual(page.wait_for_timeout.call_count, 9)


if __name__ == "__main__":
    unittest.main()
