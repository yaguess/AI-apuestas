"""Command-line argument helpers for the Betsson provider."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common_functions.constants import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS
from ..providers.betsson.scraper import DEFAULT_TIMEOUT_MS, DEFAULT_URL


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Betsson command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Capture or parse public Betsson pre-match 1X2 and moneyline result "
            "markets (no login or betting)."
        )
    )
    parser.add_argument("--format", choices=OUTPUT_FORMATS, default=DEFAULT_OUTPUT_FORMAT)
    parser.add_argument("--data-dir", type=Path, default=Path("scrap_providers/data"))
    parser.add_argument("--url", default=DEFAULT_URL, help="Source URL recorded in the output")
    parser.add_argument(
        "--html-file",
        type=Path,
        help="Parse a saved rendered HTML file locally instead of launching Chromium",
    )
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument("--headed", action="store_true", help="Show Chromium while capturing")
    parser.add_argument(
        "--homepage-only",
        action="store_true",
        help="Capture only the sports hub instead of every sport and competition page",
    )
    parser.add_argument("--print-json", action="store_true", help="Print normalized records to stdout")
    return parser

