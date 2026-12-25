"""Shared error types for the Bet365 scraper."""

from __future__ import annotations


class Bet365Error(RuntimeError):
    """A capture or parse step failed."""


class Bet365ParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
