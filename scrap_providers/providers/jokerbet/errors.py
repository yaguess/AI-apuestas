"""Shared error types for the Jokerbet scraper."""

from __future__ import annotations


class JokerbetError(RuntimeError):
    """A capture or parse step failed."""


class JokerbetScrapeError(JokerbetError):
    """A live capture failed or returned no trustworthy payload."""


class JokerbetParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
