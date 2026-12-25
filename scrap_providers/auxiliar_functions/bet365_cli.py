"""Command-line argument helpers for the Bet365 provider."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..providers.bet365.scraper import DEFAULT_TIMEOUT_MS, DEFAULT_URL
from ..common_functions.constants import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Bet365 command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    parser = argparse.ArgumentParser(
        description="Capture or parse public Bet365 pre-match 1X2 and moneyline result markets (no login or betting)."
    )
    parser.add_argument("--format", choices=OUTPUT_FORMATS, default=DEFAULT_OUTPUT_FORMAT)
    parser.add_argument("--data-dir", type=Path, default=Path("scrap_providers/data"))
    parser.add_argument("--url", default=DEFAULT_URL, help="Source URL recorded in the output")
    parser.add_argument(
        "--html-file",
        type=Path,
        help="Parse a saved rendered HTML file locally instead of launching Chromium",
    )
    parser.add_argument(
        "--single-tab",
        action="store_true",
        help="Capture only the initially selected homepage tab instead of every sport tab",
    )
    parser.add_argument(
        "--homepage-only",
        action="store_true",
        help="Visit highlighted homepage tabs only, without discovering A-Z sport routes",
    )
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument("--headed", action="store_true", help="Show Chromium while capturing")
    parser.add_argument("--print-json", action="store_true", help="Print normalized records to stdout")
    return parser
