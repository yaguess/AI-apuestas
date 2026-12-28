"""Offline tests for captures that move on as soon as a page is ready."""

from __future__ import annotations

import unittest
from unittest import mock

from scrap_providers.providers.betsson import scraper as betsson
from scrap_providers.providers.dafabet import scraper as dafabet


def table(total):
    return mock.Mock(**{"json.return_value": {"data": {"totalItemCount": total}}})


class BetssonWalkTests(unittest.TestCase):
    def test_only_a_stated_zero_counts_as_empty(self):
        self.assertTrue(betsson._states_no_events([table(0), table(0)]))
        self.assertFalse(betsson._states_no_events([table(0), table(3)]))
        self.assertFalse(betsson._states_no_events([]))
        self.assertFalse(betsson._states_no_events([mock.Mock(**{"json.return_value": {}})]))

    def test_rows_are_read_once_they_settle(self):
        page = mock.Mock(**{"evaluate.side_effect": [0, 6, 11, 11, 11, 11]})
        self.assertTrue(betsson._await_route_rows(page, "futbol/espana/la-liga"))
        self.assertEqual(page.evaluate.call_count, 6)
        page = mock.Mock(**{"evaluate.return_value": 0})
        self.assertFalse(betsson._await_route_rows(page, "futbol/espana/la-liga"))

    def test_an_unconfirmed_competition_is_loaded_in_full(self):
        walk = mock.Mock(**{"show.return_value": None})
        with mock.patch.object(betsson, "_read_competition", return_value=["row"]):
            self.assertEqual(betsson._capture_competition(walk, "futbol/a/b", 1), ["row"])
        walk.load.assert_called_once_with("futbol/a/b")

    def test_an_unconfirmed_sport_is_visited_in_its_own_page(self):
        walk = mock.Mock(**{"show.return_value": None})
        with mock.patch.object(betsson, "_visit_page", return_value=(["row"], [])) as visit:
            self.assertEqual(betsson._walk_sport(None, walk, "tenis", "", 1)[0], ["row"])
        visit.assert_called_once()


class DafabetWaitTests(unittest.TestCase):
    def capture(self, arrives_at):
        page, payloads, ticks = mock.Mock(), {}, iter(range(1, 1000))

        def wait(_):
            if next(ticks) == arrives_at:
                payloads["240"] = "[]"

        page.wait_for_timeout.side_effect = wait
        arrived = dafabet._await_payload(page, "240", payloads, dafabet.COUPON_TIMEOUT_MS)
        return arrived, page.wait_for_timeout.call_count

    def test_moves_on_when_the_prices_arrive(self):
        self.assertEqual(self.capture(5), (True, 5))

    def test_gives_up_on_a_sport_without_prices(self):
        self.assertEqual(self.capture(None), (False, 48))


if __name__ == "__main__":
    unittest.main()
