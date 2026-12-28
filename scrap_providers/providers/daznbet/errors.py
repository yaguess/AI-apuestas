"""Shared error types for the DAZN Bet scraper."""

from __future__ import annotations


class DaznbetError(RuntimeError):
    """A capture or parse step failed."""


class DaznbetParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
