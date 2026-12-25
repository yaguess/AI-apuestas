"""CLI: python -m scrap_providers.williamhill [options]."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from ...auxiliar_functions.williamhill_cli import build_parser
from ...common_functions.console import configure_console
from ...common_functions.models import Quote
from .errors import WilliamhillError
from .offline import parse_html_file
from .scraper import scrape_williamhill


def capture_williamhill(args: argparse.Namespace) -> tuple[Path, str]:
    """
    Produce the raw capture this run will parse.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command-line arguments.

    Returns
    -------
    tuple[Path, str]
        Raw capture path and the source URL recorded for its quotes.

    Raises
    ------
    WilliamhillScrapeError
        If a live capture fails, and the offline path was not requested.
    """
    if args.html_file:
        return args.html_file, args.url
    return scrape_williamhill(
        data_dir=args.data_dir,
        headless=not args.headed,
        timeout_ms=args.timeout_ms,
        url=args.url,
    )


def parse_capture(
    raw_path: Path,
    source_url: str,
    *,
    data_dir: Path,
    output_format: str,
) -> tuple[list[Quote], Path]:
    """
    Parse a raw capture and append its normalized quotes.

    Parameters
    ----------
    raw_path : Path
        Existing JSON capture to parse.
    source_url : str
        URL recorded in the normalized quotes.
    data_dir : Path
        Root directory for normalized quote storage.
    output_format : str
        Quote storage format.

    Returns
    -------
    tuple[list[Quote], Path]
        Parsed quotes and the normalized quote output path.

    Raises
    ------
    WilliamhillError
        If the capture cannot be read, parsed, or stored.
    """
    quotes, _resolved_path, quotes_path = parse_html_file(
        html_file=raw_path,
        data_dir=data_dir,
        output_format=output_format,
        source_url=source_url,
    )
    return quotes, quotes_path


def print_capture_summary(
    quotes: list[Quote],
    raw_path: Path,
    quotes_path: Path,
    print_json: bool,
) -> None:
    """
    Print captured William Hill events and output paths.

    Parameters
    ----------
    quotes : list[Quote]
        Normalized quotes captured from William Hill.
    raw_path : Path
        Path to the raw capture.
    quotes_path : Path
        Path to the normalized quotes.
    print_json : bool
        Whether normalized records should also be printed as JSON.
    """
    events: dict[str, list[str]] = defaultdict(list)
    for quote in quotes:
        events[f"[{quote.sport}] {quote.event_name}"].append(
            f"{quote.selection_name}={quote.odds_decimal}"
        )
    for event_name, prices in events.items():
        print(f"{event_name}: {' | '.join(prices)}")
    print(f"\nCaptured {len(events)} events / {len(quotes)} quotes")
    print(f"Raw: {raw_path}")
    print(f"Quotes: {quotes_path}")
    if print_json:
        print(json.dumps([quote.to_dict() for quote in quotes], ensure_ascii=False, indent=2))


def main() -> int:
    """
    Run the William Hill capture and parse command.

    Returns
    -------
    int
        Zero on success and one when capture or parsing fails.
    """
    configure_console()
    args = build_parser().parse_args()
    try:
        raw_path, source_url = capture_williamhill(args)
        quotes, quotes_path = parse_capture(
            raw_path,
            source_url,
            data_dir=args.data_dir,
            output_format=args.format,
        )
    except (WilliamhillError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print_capture_summary(quotes, raw_path, quotes_path, args.print_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

