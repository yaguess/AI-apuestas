"""Shared error types for the TonyBet scraper."""

from __future__ import annotations


class TonybetError(RuntimeError):
    """A capture or parse step failed."""


class TonybetParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
