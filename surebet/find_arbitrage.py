"""
Find cross-provider arbitrage opportunities in stored quote files.

"""

from __future__ import annotations

import argparse
import csv
import json
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Collection, Iterable

from scrap_providers.common_functions.console import configure_console
from surebet.calc import rounded_stakes
from surebet.event_details import event_lines, site_details

# What: Total amount split across the outcomes of each opportunity.
# Business rule: Stakes are suggested per 100 euros and never use more than one
# decimal, even when that rounding costs some return.
# Format: Euros.
TOTAL_STAKE = Decimal("100")


def normalize_name(value: str) -> str:
    """
    Normalize a team or event name for cross-provider matching.

    Parameters
    ----------
    value : str
        Name to normalize.

    Returns
    -------
    str
        ASCII lowercase name with punctuation removed.
    """
    normalized = unicodedata.normalize("NFKD", value or "")
    normalized = normalized.encode("ascii", "ignore").decode("ascii").lower()
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    normalized = re.sub(
        r"\b(fc|sc|cf|club|football|sport|the|de)\b",
        " ",
        normalized,
    )
    return re.sub(r"\s+", " ", normalized).strip()


def quote_files(data_dir: Path) -> list[Path]:
    """
    Find JSONL and CSV quote files below a capture root.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.

    Returns
    -------
    list[Path]
        Quote files, oldest first.
    """
    quotes_dir = data_dir / "quotes"
    if not quotes_dir.is_dir():
        return []
    single_files = sorted(
        (*quotes_dir.glob("*.jsonl"), *quotes_dir.glob("*.csv")),
        key=lambda path: str(path),
    )
    covered_providers = {path.stem for path in single_files}
    legacy_files = []
    for path in (*quotes_dir.rglob("*.jsonl"), *quotes_dir.rglob("*.csv")):
        if path in single_files:
            continue
        try:
            provider = path.relative_to(quotes_dir).parts[0]
        except (ValueError, IndexError):
            continue
        if provider not in covered_providers:
            legacy_files.append(path)
    return sorted((*single_files, *legacy_files), key=lambda path: str(path))


def read_jsonl(path: Path) -> Iterable[dict]:
    """
    Read quote records from a JSON Lines file.

    Parameters
    ----------
    path : Path
        JSON Lines quote file.

    Returns
    -------
    Iterable[dict]
        Quote records.
    """
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def read_csv(path: Path) -> Iterable[dict]:
    """
    Read quote records from a CSV file.

    Parameters
    ----------
    path : Path
        CSV quote file.

    Returns
    -------
    Iterable[dict]
        Quote records.
    """
    with path.open("r", encoding="utf-8", newline="") as handle:
        yield from csv.DictReader(handle)


def read_file(path: Path) -> Iterable[dict]:
    """
    Read quote records from JSONL or CSV.

    Parameters
    ----------
    path : Path
        Quote file.

    Returns
    -------
    Iterable[dict]
        Quote records.
    """
    if path.suffix.lower() == ".jsonl":
        yield from read_jsonl(path)
    else:
        yield from read_csv(path)


def capture_timestamp(record: dict) -> datetime:
    """
    Parse a quote capture timestamp for freshness selection.

    Parameters
    ----------
    record : dict
        Quote record.

    Returns
    -------
    datetime
        Parsed UTC timestamp, or datetime.min for missing values.
    """
    value = record.get("captured_at")
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=timezone.utc)
        return timestamp
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def usable_quote_key(record: dict) -> tuple | None:
    """
    Build a latest-quote key when a record has usable result odds.

    Parameters
    ----------
    record : dict
        Quote record.

    Returns
    -------
    tuple | None
        Provider/event/market/selection key, or None for unusable records.
    """
    market = str(record.get("market", ""))
    selection = str(record.get("selection", ""))
    allowed = (
        ("home", "draw", "away")
        if market == "1X2"
        else ("home", "away")
    )
    if market not in ("1X2", "moneyline") or selection not in allowed:
        return None
    try:
        odds = Decimal(str(record.get("odds_decimal")))
    except Exception:
        return None
    if odds <= Decimal("1"):
        return None
    home = normalize_name(str(record.get("home_team", "")))
    away = normalize_name(str(record.get("away_team", "")))
    if not home or not away:
        return None
    return (
        str(record.get("sport", "")),
        home,
        away,
        str(record.get("provider", "")),
        market,
        selection,
    )


def latest_quotes(data_dir: Path, providers: Collection[str] | None = None) -> list[dict]:
    """
    Load the latest quote for each event/provider/market/selection.

    Parameters
    ----------
    data_dir : Path
        Quote and raw capture root.
    providers : Collection[str] or None
        Providers whose quote files are read, or None for all. Files of captures
        still running must be left out because they may be half written.

    Returns
    -------
    list[dict]
        Latest usable quote records.
    """
    latest: dict[tuple, dict] = {}
    for path in quote_files(data_dir):
        if providers is not None and path.stem not in providers:
            continue
        for record in read_file(path):
            key = usable_quote_key(record)
            if key is None:
                continue
            if key not in latest or capture_timestamp(record) >= capture_timestamp(latest[key]):
                latest[key] = record
    return list(latest.values())


def event_quotes(quotes: Iterable[dict]) -> dict[tuple, list[dict]]:
    """
    Group quotes by normalized event and market.

    Parameters
    ----------
    quotes : Iterable[dict]
        Quote records.

    Returns
    -------
    dict[tuple, list[dict]]
        Event keys mapped to quote records.
    """
    grouped: dict[tuple, list[dict]] = {}
    for record in quotes:
        key = (
            str(record.get("sport", "")),
            normalize_name(str(record.get("home_team", ""))),
            normalize_name(str(record.get("away_team", ""))),
            str(record.get("market", "")),
        )
        grouped.setdefault(key, []).append(record)
    return grouped


def involved_sites(records: Iterable[dict]) -> list[dict]:
    """
    Describe the match as listed by each site behind the best odds.

    Parameters
    ----------
    records : Iterable[dict]
        Quote chosen for each outcome.

    Returns
    -------
    list[dict]
        League and kickoff details, once per provider.
    """
    sites: dict[str, dict] = {}
    for record in records:
        captured = capture_timestamp(record)
        if captured.year > datetime.min.year:
            captured = captured.astimezone()
        details = site_details(record, captured)
        sites.setdefault(details["provider"], details)
    return list(sites.values())


def opportunity_for_event(event: tuple, records: list[dict]) -> dict | None:
    """
    Build an opportunity for one event if a cross-provider arb exists.

    Arbitrages that stop being profitable with one-decimal stakes are dropped.

    Parameters
    ----------
    event : tuple
        Normalized sport, teams, and market key.
    records : list[dict]
        Quotes belonging to the event.

    Returns
    -------
    dict | None
        Opportunity record, or None.
    """
    sport, home, away, market = event
    selections = ("home", "draw", "away") if market == "1X2" else ("home", "away")
    best: dict[str, tuple[Decimal, str]] = {}
    chosen: dict[str, dict] = {}
    providers: set[str] = set()
    for record in records:
        selection = str(record.get("selection", ""))
        if selection not in selections:
            continue
        odds = Decimal(str(record.get("odds_decimal")))
        provider = str(record.get("provider", ""))
        providers.add(provider)
        if selection not in best or odds > best[selection][0]:
            best[selection] = (odds, provider)
            chosen[selection] = record
    if set(best) != set(selections) or len(providers) < 2:
        return None
    implied_sum = sum(
        (Decimal(1) / best[selection][0] for selection in selections),
        Decimal(0),
    )
    if implied_sum >= Decimal(1):
        return None
    _, payout = rounded_stakes(
        {selection: best[selection][0] for selection in selections}, TOTAL_STAKE
    )
    if payout <= TOTAL_STAKE:
        return None
    return {
        "sport": sport,
        "home": home,
        "away": away,
        "market": market,
        "implied_sum": implied_sum,
        "gross_roi": Decimal(1) / implied_sum - Decimal(1),
        "best": best,
        "oldest_capture": min(capture_timestamp(record) for record in chosen.values()),
        "sites": involved_sites(chosen[selection] for selection in selections),
    }


def find_opportunities(quotes: Iterable[dict]) -> list[dict]:
    """
    Find complete cross-provider result markets with positive gross margin.

    Parameters
    ----------
    quotes : Iterable[dict]
        Latest quote records.

    Returns
    -------
    list[dict]
        Opportunity records sorted by gross margin descending.
    """
    opportunities: list[dict] = []
    for (sport, home, away, market), records in event_quotes(quotes).items():
        opportunity = opportunity_for_event((sport, home, away, market), records)
        if opportunity is not None:
            opportunities.append(opportunity)
    return sorted(opportunities, key=lambda item: item["gross_roi"], reverse=True)


def print_opportunities(opportunities: list[dict]) -> None:
    """
    Print arbitrage opportunities in a concise table.

    Parameters
    ----------
    opportunities : list[dict]
        Opportunity records.
    """
    if not opportunities:
        print("No cross-provider arbitrage opportunities found.")
        return
    print(f"Found {len(opportunities)} cross-provider opportunity(s):")
    for opportunity in opportunities:
        stakes, payout = rounded_stakes(
            {selection: odds for selection, (odds, _) in opportunity["best"].items()},
            TOTAL_STAKE,
        )
        odds_text = " | ".join(
            f"{selection}={odds:.2f}@{provider} bet {stakes[selection]:.1f} EUR"
            for selection, (odds, provider) in opportunity["best"].items()
        )
        print(
            f"- {opportunity['home']} v {opportunity['away']} "
            f"[{opportunity['sport']} / {opportunity['market']}] "
            f"{odds_text}; implied sum={opportunity['implied_sum']:.6f}; "
            f"gross margin={opportunity['gross_roi'] * 100:.3f}%; "
            f"with these bets: {TOTAL_STAKE} EUR returns at least {payout:.2f} EUR "
            f"({(payout / TOTAL_STAKE - 1) * 100:+.2f}%)"
        )
        for line in event_lines(opportunity["sites"]):
            print(f"    {line}")


def build_parser() -> argparse.ArgumentParser:
    """
    Build the arbitrage scanner command-line parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser.
    """
    parser = argparse.ArgumentParser(
        description="Scan stored provider quotes for cross-provider arbitrage."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("scrap_providers") / "data",
    )
    parser.add_argument("--json", action="store_true")
    return parser


def json_opportunity(opportunity: dict) -> dict:
    """
    Convert one opportunity to JSON-safe values.

    Parameters
    ----------
    opportunity : dict
        Opportunity record containing Decimal values.

    Returns
    -------
    dict
        JSON-safe opportunity record.
    """
    return {
        "sport": opportunity["sport"],
        "home": opportunity["home"],
        "away": opportunity["away"],
        "market": opportunity["market"],
        "implied_sum": str(opportunity["implied_sum"]),
        "gross_roi": str(opportunity["gross_roi"]),
        "gross_margin_percent": str(opportunity["gross_roi"] * Decimal("100")),
        "best": {
            selection: [str(odds), provider]
            for selection, (odds, provider) in opportunity["best"].items()
        },
        "oldest_capture": opportunity["oldest_capture"].isoformat(),
        "sites": opportunity["sites"],
    }


def main() -> int:
    """
    Scan stored quotes and print opportunities.

    Returns
    -------
    int
        Zero after successful analysis.
    """
    configure_console()
    args = build_parser().parse_args()
    opportunities = find_opportunities(latest_quotes(args.data_dir))
    if args.json:
        print(json.dumps([json_opportunity(item) for item in opportunities]))
        return 0
    print_opportunities(opportunities)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
