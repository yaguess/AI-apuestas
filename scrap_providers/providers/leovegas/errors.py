"""Shared error types for the LeoVegas scraper."""

from __future__ import annotations


class LeovegasError(RuntimeError):
    """A capture or parse step failed."""


class LeovegasParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
