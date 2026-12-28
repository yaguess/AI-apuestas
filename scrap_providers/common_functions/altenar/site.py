"""Description of one sportsbook built on the Altenar platform."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from ..sports import is_sport_of_interest

# What: Altenar sport type to normalized sport identifier.
# Business rule: The platform numbers its sport types the same way on every
# site, unlike the names it shows, so one map keeps sports comparable. Sports
# out of scope are listed to be dropped without a warning.
# Format: Dict of platform sport type id to lowercase sport identifier.
SPORT_BY_TYPE = {
    1: "football",
    2: "horse_racing",
    3: "greyhound_racing",
    4: "tennis",
    5: "rugby_union",
    6: "snooker",
    7: "motorsport",
    9: "darts",
    11: "boxing",
    12: "basketball",
    13: "baseball",
    14: "cycling",
    15: "golf",
    16: "ice_hockey",
    17: "handball",
    18: "floorball",
    19: "volleyball",
    20: "american_football",
    21: "winter_sports",
    22: "bandy",
    23: "futsal",
    25: "curling",
    26: "australian_football",
    27: "water_polo",
    31: "cricket",
    33: "beach_volleyball",
    34: "table_tennis",
    35: "badminton",
    38: "alpine_skiing",
    39: "cross_country_skiing",
    40: "mma",
    41: "ski_jumping",
    43: "biathlon",
    53: "sailing",
    61: "wrestling",
    66: "esports",
    69: "squash",
    74: "hockey",
    82: "rugby_league",
    90: "specials",
    159: "chess",
    192: "gaelic_football",
    193: "hurling",
    217: "lacrosse",
    220: "padel",
    312: "olympic_games",
    317: "esports",
    318: "esports_football",
    320: "ebasket",
    340: "billiards",
}

# What: Altenar sport types that no identifier in scope describes.
# Business rule: Fast football (80, 95), virtual football, basketball, and
# tennis (325-327), and electronic hockey (319) borrow the names of real teams,
# so quoting them as the real sport would create false arbitrage.
# Format: Frozenset of platform sport type ids.
UNSUPPORTED_SPORT_TYPES = frozenset({80, 95, 319, 325, 326, 327})

# What: Link from the sportsbook page to one match.
# Business rule: The router most sites use; a site that ignores it declares its
# own, because the link must open the match and not the front page.
# Format: Relative URL template; ``{event_id}`` is the platform event id.
EVENT_ROUTE = "#/event/{event_id}"


@dataclass(frozen=True, slots=True)
class AltenarSite:
    """
    Everything that differs between two sportsbooks of the platform.

    Parameters
    ----------
    provider : str
        Provider slug raw captures and quotes are filed under.
    name : str
        Site name shown in messages.
    integration : str
        Identifier the platform gives the site.
    page_url : str
        Public sportsbook page, which also hosts the match pages.
    error : type[Exception]
        Error raised when a capture or parse step fails.
    scrape_error : type[Exception]
        Error raised when a live capture fails.
    parse_error : type[Exception]
        Error raised when a payload gives no trustworthy quotes.
    sports : Mapping[int, str]
        Platform sport type to normalized sport identifier.
    extra_detail_sport_types : frozenset[int]
        Sport types whose match pages this site needs read besides those every
        site needs.
    event_route : str
        Template of the link from the sportsbook page to one match.

    Note
    ----
    ``scrape_error`` must derive from ``error``, which is the only provider
    error the command-line entry point reports.
    """

    provider: str
    name: str
    integration: str
    page_url: str
    error: type[Exception]
    scrape_error: type[Exception]
    parse_error: type[Exception]
    sports: Mapping[int, str] = field(default_factory=lambda: SPORT_BY_TYPE)
    extra_detail_sport_types: frozenset[int] = frozenset()
    event_route: str = EVENT_ROUTE

    def sport_in_scope(self, sport_type: object, sport_name: object) -> str | None:
        """
        Resolve a platform sport to an identifier the project follows.

        Parameters
        ----------
        sport_type : object
            Platform sport type id.
        sport_name : object
            Name the site shows, used when the type is not mapped.

        Returns
        -------
        str | None
            Normalized sport identifier, or None when the sport is out of scope.
        """
        if sport_type in UNSUPPORTED_SPORT_TYPES:
            return None
        sport = self.sports.get(sport_type)
        if sport is None:
            sport = "_".join(str(sport_name or "unknown").lower().split())
        return sport if is_sport_of_interest(sport) else None

    def event_path(self, event_id: object) -> str:
        """
        Build the link from the sportsbook page to one match.

        Parameters
        ----------
        event_id : object
            Platform event id.

        Returns
        -------
        str
            Relative link the site's own router opens the match with.
        """
        return self.event_route.format(event_id=event_id)
