"""Bet365 public pre-match result-market scraper."""

from ...common_functions.models import Quote
from .errors import Bet365Error, Bet365ParseError
from .parser import parse_homepage_markets

__all__ = [
    "Bet365Error",
    "Bet365ParseError",
    "Quote",
    "parse_homepage_markets",
]
