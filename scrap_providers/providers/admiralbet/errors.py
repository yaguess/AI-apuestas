"""Shared error types for the AdmiralBet scraper."""

from __future__ import annotations


class AdmiralbetError(RuntimeError):
    """A capture or parse step failed."""


class AdmiralbetScrapeError(AdmiralbetError):
    """A live capture failed or returned no trustworthy payload."""


class AdmiralbetParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
