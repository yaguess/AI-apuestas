"""Command-line argument helpers for the Bwin provider."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common_functions.constants import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS
from ..providers.bwin.scraper import DEFAULT_TIMEOUT_MS


def build_parser() -> argparse.ArgumentParser:
    """
    Build the Bwin command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Capture or parse public Bwin pre-match 1X2 and moneyline result "
            "markets (no login or betting)."
        )
    )
    parser.add_argument("--format", choices=OUTPUT_FORMATS, default=DEFAULT_OUTPUT_FORMAT)
    parser.add_argument("--data-dir", type=Path, default=Path("scrap_providers/data"))
    parser.add_argument(
        "--url",
        default="",
        help="Capture one page instead of discovering and walking every route",
    )
    parser.add_argument(
        "--with-competitions",
        action="store_true",
        help="Also walk the per-competition coupons of each sport (much slower)",
    )
    parser.add_argument(
        "--html-file",
        type=Path,
        help="Parse a saved rendered HTML file locally instead of launching Chromium",
    )
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument("--headed", action="store_true", help="Show Chromium while capturing")
    parser.add_argument("--print-json", action="store_true", help="Print normalized records to stdout")
    return parser

