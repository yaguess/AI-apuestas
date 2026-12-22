"""Shared models and constants for provider scrapers."""

from .constants import (
    DEFAULT_OUTPUT_FORMAT,
    FORMAT_CSV,
    FORMAT_JSONL,
    OUTPUT_FORMATS,
)
from .models import Quote

__all__ = [
    "DEFAULT_OUTPUT_FORMAT",
    "FORMAT_CSV",
    "FORMAT_JSONL",
    "OUTPUT_FORMATS",
    "Quote",
]
