"""Command-line argument helpers for the Codere provider."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common_functions.constants import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS
from ..providers.codere.scraper import DEFAULT_TIMEOUT_MS, DEFAULT_URL


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Codere command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Capture or parse public Codere pre-match 1X2 and moneyline result "
            "markets (no login or betting)."
        )
    )
    parser.add_argument("--format", choices=OUTPUT_FORMATS, default=DEFAULT_OUTPUT_FORMAT)
    parser.add_argument("--data-dir", type=Path, default=Path("scrap_providers/data"))
    parser.add_argument("--url", default=DEFAULT_URL, help="Source URL recorded in the output")
    parser.add_argument(
        "--html-file",
        type=Path,
        help="Parse a saved rendered HTML file locally instead of launching a browser",
    )
    parser.add_argument(
        "--homepage-only",
        action="store_true",
        help=(
            "Capture the landing coupon and its highlighted competitions only, "
            "without walking every discoverable sport and competition"
        ),
    )
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument("--headed", action="store_true", help="Show the browser while capturing")
    parser.add_argument("--print-json", action="store_true", help="Print normalized records to stdout")
    return parser

