"""Parse AdmiralBet captures; the platform rules live in ``common_functions.altenar``."""

from __future__ import annotations

from datetime import datetime

from ...common_functions.altenar import AltenarSite
from ...common_functions.altenar.parser import parse_capture
from ...common_functions.models import Quote
from .errors import AdmiralbetError, AdmiralbetParseError, AdmiralbetScrapeError
from .storage import PROVIDER

# What: AdmiralBet as a site of the Altenar platform.
# Business rule: Holds all that differs from the platform's other sportsbooks;
# its public page is the only address opened and the one matches are linked to.
# Format: Platform site description.
SITE = AltenarSite(
    provider=PROVIDER,
    name="AdmiralBet",
    integration="admiralbet.es",
    page_url="https://www.admiralbet.es/es/apuestas",
    error=AdmiralbetError,
    scrape_error=AdmiralbetScrapeError,
    parse_error=AdmiralbetParseError,
)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured AdmiralBet payload.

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
    ``AdmiralbetParseError`` is raised when the payload gives no quotes.
    """
    return parse_capture(
        SITE, payload, source_url=source_url, captured_at=captured_at, raw_file=raw_file
    )
