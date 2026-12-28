"""Offline tests for the shared sport filter and virtual football naming."""

from __future__ import annotations

import contextlib
import io
import unittest

from scrap_providers.common_functions import sports
from scrap_providers.providers.leovegas import parser as leovegas
from scrap_providers.providers.paf import parser as paf


class SportsScopeTests(unittest.TestCase):
    def test_only_unrecognised_sports_are_reported_and_only_once(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.assertTrue(sports.is_sport_of_interest("football"))
            self.assertFalse(sports.is_sport_of_interest("cycling"))
            self.assertFalse(sports.is_sport_of_interest("test-new-sport"))
            self.assertFalse(sports.is_sport_of_interest("test-new-sport"))
        self.assertEqual(1, output.getvalue().count("WARNING"))
        self.assertIn("test-new-sport", output.getvalue())

    def test_virtual_football_is_not_real_football(self):
        virtual = {
            "sport": "FOOTBALL",
            "path": [{"termKey": "football"}, {"termKey": "esports_football"}],
        }
        real = {
            "sport": "FOOTBALL",
            "path": [{"termKey": "football"}, {"termKey": "spain"}],
        }
        for parser in (leovegas, paf):
            self.assertEqual("esports_football", parser._event_sport(virtual))
            self.assertEqual("football", parser._event_sport(real))


if __name__ == "__main__":
    unittest.main()
