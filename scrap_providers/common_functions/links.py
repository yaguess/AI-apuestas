"""
Build links to the match pages providers publish.
"""

from __future__ import annotations

from urllib.parse import urljoin, urlsplit

# What: URL schemes accepted for a match page.
# Business rule: The link is opened from a phone, so only web pages are useful.
# Format: Lowercase URL schemes.
WEB_SCHEMES = ("http", "https")


def event_page_url(source_url: str, path: object) -> str | None:
    """
    Resolve a provider's own match link against the captured page.

    Parameters
    ----------
    source_url : str
        URL of the page the event was captured from.
    path : object
        Link published by the provider, absolute or relative, if any.

    Returns
    -------
    str | None
        Absolute match page URL, or None when the provider gives no usable link.
    """
    if not isinstance(path, str) or not path.strip():
        return None
    try:
        url = urljoin(source_url, path.strip())
        scheme = urlsplit(url).scheme
    except ValueError:
        return None
    return url if scheme in WEB_SCHEMES else None
