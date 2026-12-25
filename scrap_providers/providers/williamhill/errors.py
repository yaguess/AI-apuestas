"""Shared error types for the William Hill scraper."""

from __future__ import annotations


class WilliamhillError(RuntimeError):
    """A capture or parse step failed."""


class WilliamhillParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
