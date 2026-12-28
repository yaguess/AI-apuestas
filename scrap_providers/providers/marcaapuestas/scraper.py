"""Read-only capture of Marca Apuestas' public content feed."""

from __future__ import annotations

from pathlib import Path

from ...common_functions.constants import DEFAULT_TIMEOUT_MS
from ...common_functions.playtech.feed import capture_site
from .parser import SITE

# What: Marca Apuestas public sportsbook page.
# Use case: Source URL recorded in every quote.
# Format: Absolute HTTPS URL.
DEFAULT_URL = SITE.page_url


def scrape_marcaapuestas(
    *,
    data_dir: Path,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public Marca Apuestas events and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    timeout_ms : int
        Maximum wait in milliseconds for each request.
    url : str
        Sportsbook URL recorded as the source of the quotes.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the source URL.

    Note
    ----
    ``MarcaapuestasScrapeError`` is raised when the feed refuses a request.
    """
    return capture_site(SITE, data_dir=data_dir, timeout_ms=timeout_ms, url=url)
