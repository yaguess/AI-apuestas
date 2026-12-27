"""Browser-context helpers shared by provider scrapers."""

from __future__ import annotations

import re

from playwright.sync_api import BrowserContext, Route

# What: Pattern of the static files a capture never reads.
# Business rule: Captures read text and prices only, and several providers run
# side by side, so images, fonts, and videos are skipped to keep memory and page
# load time low.
# Format: Regular expression matched against the absolute request URL.
HEAVY_RESOURCE_PATTERN = re.compile(
    r"\.(?:png|jpe?g|webp|avif|gif|ico|woff2?|ttf|otf|mp4|webm)(?:[?#]|$)",
    re.IGNORECASE,
)


def skip_heavy_resources(context: BrowserContext) -> None:
    """
    Keep a browser context from downloading images, fonts, and videos.

    Parameters
    ----------
    context : BrowserContext
        Browser context the capture pages are created in.
    """
    context.route(HEAVY_RESOURCE_PATTERN, _abort_request)


def _abort_request(route: Route) -> None:
    """
    Abort one intercepted request.

    Parameters
    ----------
    route : Route
        Intercepted request.
    """
    route.abort()
