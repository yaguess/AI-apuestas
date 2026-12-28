"""Offline tests for the scroll walk over a Bwin coupon."""

from __future__ import annotations

import unittest
from unittest import mock

from scrap_providers.providers.bwin import scraper as bwin


class FakeCoupon:
    """Coupon viewport that clamps its position like a browser does."""

    def __init__(self, end: int) -> None:
        self.end = end
        self.position = 0
        self.steps = 0
        self.url = "u"

    def evaluate(self, _script: str, meta: dict) -> list[int]:
        before = self.position
        self.position = min(max(before + meta["step"], 0), self.end)
        self.steps += 1
        return [before, self.position]

    def wait_for_timeout(self, _milliseconds: int) -> None:
        """Skip the pause."""


class BwinScrollTests(unittest.TestCase):
    def walk(self, *, pending: bool) -> FakeCoupon:
        coupon = FakeCoupon(end=6000)
        with (
            mock.patch.object(bwin, "_read_groups", return_value=[]),
            mock.patch.object(bwin, "_has_more_events", return_value=pending),
        ):
            bwin._walk_coupon(coupon, {})
        return coupon

    def test_walk_stops_at_the_end_of_a_long_coupon(self):
        coupon = self.walk(pending=False)
        self.assertEqual(coupon.end, coupon.position)
        self.assertLess(coupon.steps, 12)

    def test_pending_events_are_given_longer(self):
        coupon = self.walk(pending=True)
        self.assertGreater(coupon.steps, 2 * bwin.PENDING_SETTLED_STEPS)
        self.assertLess(coupon.steps, bwin.SCROLL_STEPS)


if __name__ == "__main__":
    unittest.main()
