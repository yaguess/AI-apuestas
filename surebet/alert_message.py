"""
Build the plain-text run summary sent to the phone after each scan.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Sequence

from surebet.calc import rounded_stakes
from surebet.event_details import event_lines, link_line
from surebet.find_arbitrage import TOTAL_STAKE

# What: Age above which the oldest odds of an opportunity are flagged.
# Business rule: Prices move quickly, so an opportunity built on an old quote has
# probably gone and must not look actionable on the phone.
# Format: Whole minutes.
STALE_AFTER_MINUTES = 60

# What: Minutes in one hour.
# Use case: Ages of an hour or more read better in hours on a phone.
# Format: Whole minutes.
MINUTES_PER_HOUR = 60


def quote_age_minutes(opportunity: dict, now: datetime) -> int | None:
    """
    Compute the age of the oldest odds in an opportunity.

    Parameters
    ----------
    opportunity : dict
        JSON-safe opportunity record.
    now : datetime
        Timezone-aware current time.

    Returns
    -------
    int | None
        Age in whole minutes, or None when the capture time is unknown.
    """
    captured_at = opportunity.get("oldest_capture")
    if not captured_at:
        return None
    age = now - datetime.fromisoformat(captured_at)
    return max(0, int(age.total_seconds() // 60))


def format_age(minutes: int | None) -> str:
    """
    Describe the age of the oldest odds.

    Parameters
    ----------
    minutes : int | None
        Age in whole minutes, or None when unknown.

    Returns
    -------
    str
        Readable age, with a warning when the odds are stale or undated.
    """
    if minutes is None:
        return "⚠️ odds age unknown"
    if minutes < MINUTES_PER_HOUR:
        text = f"{minutes} min"
    else:
        text = f"{minutes // MINUTES_PER_HOUR} h {minutes % MINUTES_PER_HOUR} min"
    if minutes > STALE_AFTER_MINUTES:
        return f"⚠️ oldest odds {text} old, recheck"
    return f"Oldest odds: {text} old"


def bet_lines(opportunity: dict, stakes: dict[str, Decimal]) -> list[str]:
    """
    Describe each bet with its amount followed by where to place it.

    Parameters
    ----------
    opportunity : dict
        JSON-safe opportunity record.
    stakes : dict[str, Decimal]
        Euros to bet on each outcome.

    Returns
    -------
    list[str]
        One bet line per outcome, each followed by its link when known.
    """
    lines: list[str] = []
    for selection, (odds, provider) in opportunity["best"].items():
        lines.append(
            f"  {selection}: {Decimal(odds):.2f} @ {provider} → bet {stakes[selection]:.1f} €"
        )
        link = link_line(opportunity.get("sites", []), provider)
        if link:
            lines.append(f"    {link}")
    return lines


def format_opportunity(opportunity: dict, now: datetime) -> str:
    """
    Format one opportunity as a text block.

    Parameters
    ----------
    opportunity : dict
        JSON-safe opportunity record.
    now : datetime
        Timezone-aware current time.

    Returns
    -------
    str
        Multi-line description of the opportunity.
    """
    roi = Decimal(opportunity["gross_roi"])
    stakes, payout = rounded_stakes(
        {selection: Decimal(odds) for selection, (odds, _) in opportunity["best"].items()},
        TOTAL_STAKE,
    )
    lines = [
        f"{roi * 100:.2f}%",
        f"{opportunity['home'].title()} v {opportunity['away'].title()}",
        f"{opportunity['sport'].replace('_', ' ')} / {opportunity['market']}",
        *event_lines(opportunity.get("sites", [])),
    ]
    lines.extend(bet_lines(opportunity, stakes))
    lines.append(
        f"{TOTAL_STAKE} € returns at least {payout:.2f} € "
        f"({(payout / TOTAL_STAKE - 1) * 100:+.2f}%)"
    )
    lines.append(format_age(quote_age_minutes(opportunity, now)))
    return "\n".join(lines)


def build_run_summary(
    opportunities: Sequence[dict],
    failed_providers: Sequence[str],
    now: datetime,
) -> list[str]:
    """
    Build the text blocks describing one finished run.

    Parameters
    ----------
    opportunities : Sequence[dict]
        JSON-safe opportunity records, best first.
    failed_providers : Sequence[str]
        Providers whose capture failed in this run.
    now : datetime
        Timezone-aware current time, in the timezone to display.

    Returns
    -------
    list[str]
        Header block followed by one block per opportunity.
    """
    header = [
        f"Run finished {now:%d/%m %H:%M}",
        f"Opportunities: {len(opportunities)}",
    ]
    if failed_providers:
        header.append("⚠️ Failed: " + ", ".join(failed_providers))
    return ["\n".join(header)] + [
        format_opportunity(opportunity, now) for opportunity in opportunities
    ]


def build_progress_summary(
    opportunities: Sequence[dict],
    finished: int,
    total: int,
    now: datetime,
) -> list[str]:
    """
    Build the text blocks describing a run that is still capturing.

    Parameters
    ----------
    opportunities : Sequence[dict]
        JSON-safe opportunity records found so far, best first.
    finished : int
        Number of providers whose capture has ended.
    total : int
        Number of providers in the run.
    now : datetime
        Timezone-aware current time, in the timezone to display.

    Returns
    -------
    list[str]
        Header block followed by one block per opportunity.
    """
    header = (
        f"Run in progress {now:%d/%m %H:%M} ({finished}/{total} sites)\n"
        f"Opportunities so far: {len(opportunities)}"
    )
    return [header] + [format_opportunity(opportunity, now) for opportunity in opportunities]


def list_events(title: str, opportunities: Sequence[dict]) -> list[str]:
    """
    List event names under a title.

    Parameters
    ----------
    title : str
        Heading of the list.
    opportunities : Sequence[dict]
        JSON-safe opportunity records.

    Returns
    -------
    list[str]
        One text block, or nothing when there are no opportunities.
    """
    if not opportunities:
        return []
    names = [f"- {item['home'].title()} v {item['away'].title()}" for item in opportunities]
    return ["\n".join([title, *names])]


def build_check_summary(
    available: Sequence[dict],
    gone: Sequence[dict],
    unverified: Sequence[dict],
    now: datetime,
) -> list[str]:
    """
    Build the text blocks answering a recheck request.

    Parameters
    ----------
    available : Sequence[dict]
        Opportunities confirmed with fresh odds.
    gone : Sequence[dict]
        Opportunities that no longer qualify.
    unverified : Sequence[dict]
        Opportunities whose providers could not be recaptured.
    now : datetime
        Timezone-aware current time, in the timezone to display.

    Returns
    -------
    list[str]
        Header, available opportunities, and lists of the remaining ones.
    """
    return [
        f"Check finished {now:%d/%m %H:%M}\nStill available: {len(available)}",
        *(format_opportunity(item, now) for item in available),
        *list_events("❌ No longer available:", gone),
        *list_events("⚠️ Couldn't verify (site failed):", unverified),
    ]
