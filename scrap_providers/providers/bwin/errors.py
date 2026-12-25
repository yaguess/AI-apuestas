"""Shared error types for the Bwin scraper."""

from __future__ import annotations


class BwinError(RuntimeError):
    """A capture or parse step failed."""


class BwinParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
