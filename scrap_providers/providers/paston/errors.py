"""Shared error types for the Pastón scraper."""

from __future__ import annotations


class PastonError(RuntimeError):
    """A capture or parse step failed."""


class PastonScrapeError(PastonError):
    """A live capture failed or returned no trustworthy payload."""


class PastonParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
