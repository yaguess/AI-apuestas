"""Shared error types for the Dafabet scraper."""

from __future__ import annotations


class DafabetError(RuntimeError):
    """A capture or parse step failed."""


class DafabetParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
