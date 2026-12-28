"""
Describe when and in which league an opportunity's match is played.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Iterable, Sequence

# What: Days between the capture and the match for each relative day label.
# Business rule: Sites print near matches as a relative day instead of a date.
# Format: Lowercase label without accents mapped to whole days.
RELATIVE_DAYS = {"hoy": 0, "esta noche": 0, "manana": 1}

# What: Month number of each Spanish month abbreviation.
# Business rule: Sites print dates in Spanish, such as ``Dom 27 dic``.
# Format: Lowercase three-letter abbreviation mapped to 1-12.
MONTH_NUMBERS = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12,
}

# What: Pattern of a label naming a day and a month.
# Business rule: The weekday some sites add before it is not needed.
# Format: Regular expression with named groups day and month.
NAMED_DATE_PATTERN = re.compile(r"\b(?P<day>\d{1,2}) (?:de )?(?P<month>[a-z]{3})")

# What: Pattern of a fully numeric date, such as ``24.12.2026``.
# Business rule: Some sites print day, month, and year as numbers.
# Format: Regular expression with named groups day, month, and year.
NUMERIC_DATE_PATTERN = re.compile(
    r"\b(?P<day>\d{1,2})[./](?P<month>\d{1,2})[./](?P<year>\d{4}|\d{2})\b"
)

# What: Pattern of a countdown label, such as ``Comienza en 58 min``.
# Business rule: Bwin prints no clock time shortly before a match starts.
# Format: Regular expression with the named group minutes.
COUNTDOWN_PATTERN = re.compile(r"\ben (?P<minutes>\d+) min")

# What: How far in the past a date without a year may lie.
# Business rule: ``9 ene`` read in December belongs to the next year, while
# yesterday's date must not jump a year ahead.
# Format: Time span.
PAST_DATE_MARGIN = timedelta(days=30)

# What: Largest kickoff difference between sites treated as the same match.
# Business rule: Sites round start times, but a bigger gap can mean different
# matches between clubs of the same name, such as the men's and women's teams.
# Format: Time span.
KICKOFF_TOLERANCE = timedelta(minutes=30)

# What: Display formats of a kickoff with and without a known clock time.
# Business rule: Matches the day/month order used in the rest of the message.
# Format: strftime patterns.
KICKOFF_FORMAT = "%d/%m %H:%M"
KICKOFF_DATE_FORMAT = "%d/%m"


def plain_label(label: str) -> str:
    """
    Reduce a date label to lowercase text without accents.

    Parameters
    ----------
    label : str
        Date label printed by a site.

    Returns
    -------
    str
        Comparable label.
    """
    decomposed = unicodedata.normalize("NFKD", label)
    return decomposed.encode("ascii", "ignore").decode("ascii").strip().lower()


def named_date(label: str, captured: date) -> date | None:
    """
    Read a label naming a day and month, inferring its year.

    Parameters
    ----------
    label : str
        Plain date label.
    captured : date
        Local day the label was read.

    Returns
    -------
    date | None
        Match day, or None when the label names no valid date.
    """
    match = NAMED_DATE_PATTERN.search(label)
    if match is None or match["month"] not in MONTH_NUMBERS:
        return None
    month, day = MONTH_NUMBERS[match["month"]], int(match["day"])
    for year in (captured.year, captured.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= captured - PAST_DATE_MARGIN:
            return candidate
    return None


def numeric_date(label: str) -> date | None:
    """
    Read a fully numeric date label.

    Parameters
    ----------
    label : str
        Plain date label.

    Returns
    -------
    date | None
        Match day, or None when the label is not a valid numeric date.
    """
    match = NUMERIC_DATE_PATTERN.search(label)
    if match is None:
        return None
    try:
        return date(2000 + int(match["year"]) % 100, int(match["month"]), int(match["day"]))
    except ValueError:
        return None


def match_day(label: str, captured: date) -> date | None:
    """
    Resolve any supported date label to a calendar day.

    Parameters
    ----------
    label : str
        Plain date label.
    captured : date
        Local day the label was read.

    Returns
    -------
    date | None
        Match day, or None when the label is not understood.
    """
    if label in RELATIVE_DAYS:
        return captured + timedelta(days=RELATIVE_DAYS[label])
    return numeric_date(label) or named_date(label, captured)


def join_clock(day: date, clock: str | None) -> str:
    """
    Combine a match day with its start time.

    Parameters
    ----------
    day : date
        Match day.
    clock : str | None
        Local start time such as ``9:45``, when the site prints one.

    Returns
    -------
    str
        ISO date and time, or only the date when the time is not usable.
    """
    try:
        moment = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M")
    except ValueError:
        return day.isoformat()
    return moment.isoformat(timespec="minutes")


def kickoff_iso(label: str | None, clock: str | None, captured: datetime) -> str | None:
    """
    Resolve a site's date label and clock time to an ISO kickoff.

    Parameters
    ----------
    label : str | None
        Date label printed by the site.
    clock : str | None
        Local start time such as ``9:45``, when the site prints one.
    captured : datetime
        Local time the label was read, or datetime.min when unknown.

    Returns
    -------
    str | None
        Local date and time, only the date when no time is known, or None when
        the label is not understood or its capture time is unknown.
    """
    if captured.year == datetime.min.year:
        return None
    plain = plain_label(label or "")
    countdown = COUNTDOWN_PATTERN.search(plain)
    if countdown:
        moment = captured + timedelta(minutes=int(countdown["minutes"]))
        return moment.replace(tzinfo=None).isoformat(timespec="minutes")
    day = match_day(plain, captured.date())
    return join_clock(day, clock) if day else None


def site_details(record: dict, captured: datetime) -> dict:
    """
    Extract the league and kickoff one site gives for a match.

    Parameters
    ----------
    record : dict
        Quote record.
    captured : datetime
        Local time the quote was captured.

    Returns
    -------
    dict
        JSON-safe provider, league, ISO kickoff, and page links.
    """
    return {
        "provider": str(record.get("provider", "")),
        "league": str(record.get("competition") or "").strip(),
        "kickoff": kickoff_iso(
            record.get("event_date_label"), record.get("event_time_local"), captured
        ),
        "event_url": record.get("event_url") or None,
        "source_url": record.get("source_url") or None,
    }


def format_kickoff(kickoff: str | None) -> str:
    """
    Format an ISO kickoff for reading.

    Parameters
    ----------
    kickoff : str | None
        ISO date, with or without a time.

    Returns
    -------
    str
        Day and month, plus the time when known.
    """
    if not kickoff:
        return "time unknown"
    pattern = KICKOFF_FORMAT if "T" in kickoff else KICKOFF_DATE_FORMAT
    return datetime.fromisoformat(kickoff).strftime(pattern)


def main_league(sites: Iterable[dict]) -> str:
    """
    Choose the league name to show for a match.

    Parameters
    ----------
    sites : Iterable[dict]
        Site details of the match.

    Returns
    -------
    str
        League name, or an empty string when no site gives one.

    Note
    ----
    The longest name wins because it usually includes the country.
    """
    return max((site["league"] for site in sites), key=len, default="")


def main_kickoff(sites: Iterable[dict]) -> str | None:
    """
    Choose the kickoff to show for a match.

    Parameters
    ----------
    sites : Iterable[dict]
        Site details of the match.

    Returns
    -------
    str | None
        Most complete ISO kickoff, or None when no site gives one.
    """
    return max((site["kickoff"] for site in sites if site["kickoff"]), key=len, default=None)


def kickoffs_differ(sites: Iterable[dict]) -> bool:
    """
    Tell whether the sites place the match at clearly different times.

    Parameters
    ----------
    sites : Iterable[dict]
        Site details of the match.

    Returns
    -------
    bool
        True when the kickoffs may belong to different matches.
    """
    known = [site["kickoff"] for site in sites if site["kickoff"]]
    timed = [datetime.fromisoformat(kickoff) for kickoff in known if "T" in kickoff]
    if timed and max(timed) - min(timed) > KICKOFF_TOLERANCE:
        return True
    dates_only = {kickoff for kickoff in known if "T" not in kickoff}
    days = dates_only | {moment.date().isoformat() for moment in timed}
    return bool(dates_only) and len(days) > 1


def link_line(sites: Iterable[dict], provider: str) -> str | None:
    """
    Describe where to place a bet with one provider.

    Parameters
    ----------
    sites : Iterable[dict]
        Details from every site involved in the bets.
    provider : str
        Provider taking the bet.

    Returns
    -------
    str | None
        Match page link, the site's general page when it publishes no match
        link, or None when neither is known.
    """
    site = next((item for item in sites if item["provider"] == provider), {})
    if site.get("event_url"):
        return f"Match page: {site['event_url']}"
    if site.get("source_url"):
        return f"Site page (find the match there): {site['source_url']}"
    return None


def event_lines(sites: Sequence[dict]) -> list[str]:
    """
    Describe the league and kickoff of a match.

    Parameters
    ----------
    sites : Sequence[dict]
        Details from every site involved in the bets.

    Returns
    -------
    list[str]
        League and kickoff lines, or a warning with each site's own details
        when their kickoffs differ.
    """
    if kickoffs_differ(sites):
        return ["⚠️ Start times differ, may not be the same match:"] + [
            f"  {site['provider']}: {format_kickoff(site['kickoff'])}, "
            f"{site['league'] or 'league unknown'}"
            for site in sites
        ]
    league, kickoff = main_league(sites), main_kickoff(sites)
    lines = [f"🏆 {league}"] if league else []
    return lines + ([f"🕒 {format_kickoff(kickoff)}"] if kickoff else [])
