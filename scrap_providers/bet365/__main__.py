"""CLI: python -m scrap_providers.bet365 [options]."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from .errors import Bet365Error
from .offline import parse_html_file
from .scraper import DEFAULT_URL, scrape_bet365


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Capture or parse public Bet365 pre-match 1X2 and moneyline result markets (no login or betting)."
    )
    parser.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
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
    parser.add_argument("--timeout-ms", type=int, default=45_000)
    parser.add_argument("--headed", action="store_true", help="Show Chromium while capturing")
    parser.add_argument("--print-json", action="store_true", help="Print normalized records to stdout")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.html_file:
            quotes, raw_path, quotes_path = parse_html_file(
                html_file=args.html_file,
                data_dir=args.data_dir,
                output_format=args.format,
                source_url=args.url,
            )
        else:
            quotes, raw_path, quotes_path = scrape_bet365(
                data_dir=args.data_dir,
                output_format=args.format,
                headless=not args.headed,
                timeout_ms=args.timeout_ms,
                url=args.url,
                all_tabs=not args.single_tab,
                all_sections=not args.homepage_only and not args.single_tab,
            )
    except (Bet365Error, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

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
    if args.print_json:
        print(json.dumps([quote.to_dict() for quote in quotes], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
