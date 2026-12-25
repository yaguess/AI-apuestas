"""Shared error types for the Luckia scraper."""

from __future__ import annotations


class LuckiaError(RuntimeError):
    """A capture or parse step failed."""


class LuckiaParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
