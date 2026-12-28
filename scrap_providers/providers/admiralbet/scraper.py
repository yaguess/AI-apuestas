"""Read-only capture of AdmiralBet's public pre-match sportsbook."""

from __future__ import annotations

from pathlib import Path

from ...common_functions.altenar.feed import capture_site
from ...common_functions.constants import DEFAULT_TIMEOUT_MS
from .parser import SITE

# What: AdmiralBet public sportsbook page.
# Use case: Default navigation target for live captures.
# Format: Absolute HTTPS URL.
DEFAULT_URL = SITE.page_url


def scrape_admiralbet(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
) -> tuple[Path, str]:
    """
    Capture public AdmiralBet events and save the raw payload.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for the page and for each document.
    url : str
        Sportsbook page to open.

    Returns
    -------
    tuple[Path, str]
        Saved raw payload path and the URL the capture started from.

    Note
    ----
    ``AdmiralbetScrapeError`` is raised when the page or feed refuses the visit.
    """
    return capture_site(
        SITE, data_dir=data_dir, headless=headless, timeout_ms=timeout_ms, url=url
    )
