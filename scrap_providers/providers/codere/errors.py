"""Shared error types for the Codere scraper."""

from __future__ import annotations


class CodereError(RuntimeError):
    """A capture or parse step failed."""


class CodereParseError(ValueError):
    """The page structure no longer provides trustworthy quotes."""
