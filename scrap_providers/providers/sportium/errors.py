"""Shared error types for the Sportium scraper."""

from __future__ import annotations


class SportiumError(RuntimeError):
    """A capture or parse step failed."""


class SportiumParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
