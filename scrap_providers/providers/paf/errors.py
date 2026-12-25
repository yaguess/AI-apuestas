"""Shared error types for the PAF scraper."""

from __future__ import annotations


class PafError(RuntimeError):
    """A capture or parse step failed."""


class PafParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
