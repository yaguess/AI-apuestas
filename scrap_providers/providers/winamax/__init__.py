"""Winamax public pre-match result-market scraper."""

from ...common_functions.models import Quote
from .errors import WinamaxError, WinamaxParseError
from .parser import parse_captured_events

__all__ = [
    "Quote",
    "WinamaxError",
    "WinamaxParseError",
    "parse_captured_events",
]

