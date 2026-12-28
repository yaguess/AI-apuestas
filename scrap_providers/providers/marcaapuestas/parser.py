"""Parse Marca Apuestas captures; the platform rules live in ``common_functions.playtech``."""

from __future__ import annotations

from datetime import datetime

from ...common_functions.models import Quote
from ...common_functions.playtech import PlaytechSite
from ...common_functions.playtech.parser import parse_capture
from .errors import MarcaapuestasError, MarcaapuestasParseError, MarcaapuestasScrapeError
from .storage import PROVIDER

# What: Marca Apuestas as a site of the Playtech platform.
# Business rule: Holds all that differs from the platform's other sportsbooks.
# The site's robots rules exclude its match pages, so matches carry no link.
# Format: Platform site description.
SITE = PlaytechSite(
    provider=PROVIDER,
    name="Marca Apuestas",
    page_url="https://www.marcaapuestas.es/apuestas",
    feed_root="https://sportswidget-cdn.marcaapuestas.es/v2",
    error=MarcaapuestasError,
    scrape_error=MarcaapuestasScrapeError,
    parse_error=MarcaapuestasParseError,
)


def parse_captured_events(
    payload: str,
    *,
    source_url: str,
    captured_at: datetime,
    raw_file: str = "",
) -> list[Quote]:
    """
    Extract result-market quotes from a captured Marca Apuestas payload.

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
    ``MarcaapuestasParseError`` is raised when the payload gives no quotes.
    """
    return parse_capture(
        SITE, payload, source_url=source_url, captured_at=captured_at, raw_file=raw_file
    )
