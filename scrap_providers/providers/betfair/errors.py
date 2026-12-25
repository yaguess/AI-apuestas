"""Shared error types for the Betfair scraper."""

from __future__ import annotations


class BetfairError(RuntimeError):
    """A capture or parse step failed."""


class BetfairParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
