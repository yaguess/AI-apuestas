"""Shared error types for the Interwetten scraper."""

from __future__ import annotations


class InterwettenError(RuntimeError):
    """A capture or parse step failed."""


class InterwettenParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
