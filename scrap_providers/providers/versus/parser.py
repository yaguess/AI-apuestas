"""Parse Versus captures; the platform rules live in ``common_functions.playtech``."""

from __future__ import annotations

from datetime import datetime

from ...common_functions.models import Quote
from ...common_functions.playtech import PlaytechSite
from ...common_functions.playtech.parser import parse_capture, resolve_sport
from .errors import VersusError, VersusParseError, VersusScrapeError
from .storage import PROVIDER

__all__ = ["EVENT_PATH", "SITE", "parse_captured_events", "resolve_sport"]

# What: Page of one match on the public site.
# Business rule: Alerts link straight to the match; the site builds its own match
# links this way.
# Format: Path template with the feed's sport name and event number.
EVENT_PATH = "/apuestas/sports/{sport}/events/{event_id}"

# What: Versus as a site of the Playtech platform.
# Business rule: Holds all that differs from the platform's other sportsbooks.
# Format: Platform site description.
SITE = PlaytechSite(
    provider=PROVIDER,
    name="Versus",
    page_url="https://www.versus.es/apuestas",
    feed_root="https://sportswidget-cdn.versus.es/v2",
    error=VersusError,
    scrape_error=VersusScrapeError,
    parse_error=VersusParseError,
    event_path_template=EVENT_PATH,
)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured Versus payload.

    Parameters
    ----------
    payload : str
        JSON text written by the live capture.
    source_url : str
        URL associated with the capture.
    captured_at : datetime
        UTC capture timestamp.
    raw_file : str
        Source capture path.

    Returns
    -------
    list[Quote]
        Quotes of every fully priced result market.

    Note
    ----
    ``VersusParseError`` is raised when the payload gives no quotes.
    """
    return parse_capture(
        SITE, payload, source_url=source_url, captured_at=captured_at, raw_file=raw_file
    )
