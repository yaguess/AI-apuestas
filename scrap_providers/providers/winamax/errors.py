"""Shared error types for the Winamax scraper."""

from __future__ import annotations


class WinamaxError(RuntimeError):
    """A capture or parse step failed."""


class WinamaxParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
