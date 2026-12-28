"""Command line shared by the sportsbooks built on the Altenar platform."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from ..console import configure_console
from ..constants import DEFAULT_OUTPUT_FORMAT, DEFAULT_TIMEOUT_MS, OUTPUT_FORMATS
from ..models import Quote
from .feed import capture_site
from .offline import parse_capture_file
from .site import AltenarSite


def build_site_parser(site: AltenarSite) -> argparse.ArgumentParser:
    """
    Build the command-line argument parser of a site.

    Parameters
    ----------
    site : AltenarSite
        Sportsbook the command captures.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for live and offline captures.
    """
    parser = argparse.ArgumentParser(
        description=(
            f"Capture or parse public {site.name} pre-match 1X2 and moneyline "
            "result markets (no login or betting)."
        )
    )
    parser.add_argument("--format", choices=OUTPUT_FORMATS, default=DEFAULT_OUTPUT_FORMAT)
    parser.add_argument("--data-dir", type=Path, default=Path("scrap_providers/data"))
    parser.add_argument("--url", default=site.page_url, help="Source URL recorded in the output")
    parser.add_argument(
        "--html-file",
        type=Path,
        help="Parse a saved JSON capture locally instead of launching Chromium",
    )
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument("--headed", action="store_true", help="Show Chromium while capturing")
    parser.add_argument("--print-json", action="store_true", help="Print normalized records to stdout")
    return parser


def run_site(site: AltenarSite, args: argparse.Namespace) -> int:
    """
    Run the capture and parse command of a site.

    Parameters
    ----------
    site : AltenarSite
        Sportsbook to capture.
    args : argparse.Namespace
        Arguments read by the parser of ``build_site_parser``.

    Returns
    -------
    int
        Zero on success and one when capture or parsing fails.
    """
    configure_console()
    try:
        raw_path = args.html_file or capture_site(
            site,
            data_dir=args.data_dir,
            headless=not args.headed,
            timeout_ms=args.timeout_ms,
            url=args.url,
        )[0]
        quotes, raw_path, quotes_path = parse_capture_file(
            site,
            html_file=raw_path,
            data_dir=args.data_dir,
            source_url=args.url,
            output_format=args.format,
        )
    except (site.error, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    _print_summary(quotes, raw_path, quotes_path)
    if args.print_json:
        print(json.dumps([quote.to_dict() for quote in quotes], ensure_ascii=False, indent=2))
    return 0


def _print_summary(quotes: list[Quote], raw_path: Path, quotes_path: Path) -> None:
    """
    Print the captured events and the output paths.

    Parameters
    ----------
    quotes : list[Quote]
        Normalized quotes.
    raw_path : Path
        Path to the raw capture.
    quotes_path : Path
        Path to the normalized quotes.
    """
    events: dict[tuple[str | None, str], list[str]] = defaultdict(list)
    for quote in quotes:
        events[quote.event_url, f"[{quote.sport}] {quote.event_name}"].append(
            f"{quote.selection_name}={quote.odds_decimal}"
        )
    for (_, event_name), prices in events.items():
        print(f"{event_name}: {' | '.join(prices)}")
    print(f"\nCaptured {len(events)} events / {len(quotes)} quotes")
    print(f"Raw: {raw_path}")
    print(f"Quotes: {quotes_path}")
