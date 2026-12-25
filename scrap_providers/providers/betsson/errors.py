"""Shared error types for the Betsson scraper."""

from __future__ import annotations


class BetssonError(RuntimeError):
    """A capture or parse step failed."""


class BetssonParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
