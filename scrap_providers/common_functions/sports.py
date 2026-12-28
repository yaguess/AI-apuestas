"""Sports the project is interested in, as listed in the root README."""

from __future__ import annotations

import sys

# What: Normalized identifiers of every sport in scope.
# Business rule: Mirrors the "Sports" section of the root README. Several
# providers name the same family differently (virtual football, Gaelic games),
# so each identifier already in use is listed.
# Format: Frozenset of lowercase sport identifiers.
SPORTS_OF_INTEREST = frozenset(
    {
        "american_football",
        "australian_football",
        "badminton",
        "bandy",
        "baseball",
        "basketball",
        "beach_volleyball",
        "billiards",
        "bowling",
        "boxing",
        "chess",
        "combat_sports",
        "cricket",
        "curling",
        "darts",
        "disc_golf",
        "eamerican",
        "ebasket",
        "efootball",
        "esports",
        "esports_football",
        "floorball",
        "football",
        "futsal",
        "gaelic_football",
        "gaelic_games",
        "gaelic_sports",
        "golf",
        "handball",
        "hockey",
        "hurling",
        "ice_hockey",
        "lacrosse",
        "mma",
        "padel",
        "pelota",
        "rugby_league",
        "rugby_union",
        "snooker",
        "squash",
        "table_tennis",
        "tennis",
        "volleyball",
        "water_polo",
        "wrestling",
        "wwe_pro_wrestling",
    }
)

# What: Identifiers providers map that are deliberately out of scope.
# Business rule: These sell outright winners or are not sports, so dropping them
# is expected; any other dropped name may be a listed sport under a new label.
# Format: Frozenset of lowercase sport identifiers.
KNOWN_OUT_OF_SCOPE = frozenset(
    {
        "alpine_skiing",
        "biathlon",
        "cine",
        "cross_country_skiing",
        "cycling",
        "formula_1",
        "greyhound_racing",
        "horse_racing",
        "motorsport",
        "motorsports",
        "musica",
        "nascar",
        "olympic_games",
        "politica",
        "politics",
        "sailing",
        "ski_jumping",
        "special",
        "specials",
        "speedway",
        "winter_sports",
    }
)

# What: Unrecognised names already reported by this process.
# Business rule: A sport is checked once per event, and one warning is enough.
# Format: Mutable set of sport identifiers.
_reported: set[str] = set()


def is_sport_of_interest(sport: str) -> bool:
    """
    Tell whether a normalized sport is in scope.

    Parameters
    ----------
    sport : str
        Normalized sport identifier.

    Returns
    -------
    bool
        True when the README lists the sport.

    Note
    ----
    A name that is neither listed nor known to be out of scope is reported once
    on standard error, because it may be a listed sport that needs a mapping.
    """
    if sport in SPORTS_OF_INTEREST:
        return True
    if sport not in KNOWN_OUT_OF_SCOPE and sport not in _reported:
        _reported.add(sport)
        print(
            f"WARNING: Unrecognised sport {sport!r} was dropped; map it if the README lists it.",
            file=sys.stderr,
        )
    return False
