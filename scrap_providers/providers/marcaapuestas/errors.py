"""Shared error types for the Marca Apuestas scraper."""

from __future__ import annotations


class MarcaapuestasError(RuntimeError):
    """A capture or parse step failed."""


class MarcaapuestasScrapeError(MarcaapuestasError):
    """A live capture failed or returned no trustworthy payload."""


class MarcaapuestasParseError(ValueError):
    """The payload no longer provides trustworthy result quotes."""
