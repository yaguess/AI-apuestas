"""Shared error types for the OlyBet scraper."""

from __future__ import annotations


class OlybetError(RuntimeError):
    """A capture or parse step failed."""


class OlybetParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
