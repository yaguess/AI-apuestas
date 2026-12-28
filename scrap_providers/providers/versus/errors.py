"""Shared error types for the Versus scraper."""

from __future__ import annotations


class VersusError(RuntimeError):
    """A capture or parse step failed."""


class VersusScrapeError(VersusError):
    """A live capture failed or returned no trustworthy payload."""


class VersusParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
