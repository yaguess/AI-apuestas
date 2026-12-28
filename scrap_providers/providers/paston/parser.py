"""Parse Pastón captures; the platform rules live in ``common_functions.altenar``."""

from __future__ import annotations

from datetime import datetime

from ...common_functions.altenar import AltenarSite
from ...common_functions.altenar.parser import parse_capture
from ...common_functions.models import Quote
from .errors import PastonError, PastonParseError, PastonScrapeError
from .storage import PROVIDER

# What: Sports whose match page adds a result only on this site.
# Business rule: Basketball (12) lists the winner counting overtime, while its
# match page also sells the three-way result of regular time.
# Format: Frozenset of platform sport type ids.
EXTRA_DETAIL_SPORT_TYPES = frozenset({12})

# What: Link from the sportsbook page to one match.
# Business rule: The page drops the platform's usual fragment and opens the front
# page; it reads the match from this parameter instead.
# Format: Relative URL template; ``{event_id}`` is the platform event id.
PASTON_EVENT_ROUTE = "?ar=/event/{event_id}"

# What: Pastón as a site of the Altenar platform.
# Business rule: Holds all that differs from the platform's other sportsbooks;
# its public page is the only address opened and the one matches are linked to.
# Format: Platform site description.
SITE = AltenarSite(
    provider=PROVIDER,
    name="Pastón",
    integration="paston2",
    page_url="https://www.paston.es/apuestas-deportivas",
    error=PastonError,
    scrape_error=PastonScrapeError,
    parse_error=PastonParseError,
    extra_detail_sport_types=EXTRA_DETAIL_SPORT_TYPES,
    event_route=PASTON_EVENT_ROUTE,
)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured Pastón payload.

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
    ``PastonParseError`` is raised when the payload gives no quotes.
    """
    return parse_capture(
        SITE, payload, source_url=source_url, captured_at=captured_at, raw_file=raw_file
    )
