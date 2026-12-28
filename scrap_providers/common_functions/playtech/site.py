"""Description of one sportsbook built on the Playtech platform."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PlaytechSite:
    """
    Everything that differs between two sportsbooks of the platform.

    Parameters
    ----------
    provider : str
        Provider slug raw captures and quotes are filed under.
    name : str
        Site name shown in messages.
    page_url : str
        Public sportsbook page recorded as the source of the quotes.
    feed_root : str
        Root of the public content feed, without a trailing slash.
    error : type[Exception]
        Error raised when a capture or parse step fails.
    scrape_error : type[Exception]
        Error raised when a live capture fails.
    parse_error : type[Exception]
        Error raised when a payload gives no trustworthy quotes.
    event_path_template : str or None
        Path of a match page with ``sport`` and ``event_id`` fields, or None when
        the site's matches are not linked.

    Note
    ----
    ``scrape_error`` must derive from ``error``, which is the only provider
    error the command-line entry point reports.
    """

    provider: str
    name: str
    page_url: str
    feed_root: str
    error: type[Exception]
    scrape_error: type[Exception]
    parse_error: type[Exception]
    event_path_template: str | None = None

    def event_path(self, feed_sport: str, event_id: int) -> str | None:
        """
        Build the path of one match page.

        Parameters
        ----------
        feed_sport : str
            Feed sport name.
        event_id : int
            Feed event number.

        Returns
        -------
        str or None
            Path on the public site, or None when matches are not linked.
        """
        if self.event_path_template is None:
            return None
        return self.event_path_template.format(sport=feed_sport, event_id=event_id)
