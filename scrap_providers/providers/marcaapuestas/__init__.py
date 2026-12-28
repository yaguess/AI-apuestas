"""Marca Apuestas public pre-match result-market scraper."""

from ...common_functions.models import Quote
from .errors import MarcaapuestasError, MarcaapuestasParseError
from .parser import parse_captured_events

__all__ = [
    "MarcaapuestasError",
    "MarcaapuestasParseError",
    "Quote",
    "parse_captured_events",
]
