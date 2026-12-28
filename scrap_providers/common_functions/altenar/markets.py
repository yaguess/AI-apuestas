"""Recognise the full-match result markets of the Altenar platform."""

from __future__ import annotations

from typing import Any, Iterator

from ..constants import MARKET_1X2, MARKET_MONEYLINE

# What: Odd types of the home win, the draw, and the away win.
# Business rule: The platform numbers the outcomes of every result market this
# way, whatever language the names are shown in.
# Format: Platform odd type ids.
HOME_ODD_TYPE = 1
DRAW_ODD_TYPE = 2
AWAY_ODD_TYPE = 3

# What: Market type to the normalized market it settles.
# Business rule: Only results of the whole match qualify: 1 is the three-way
# result; 186 a plain winner; 219, 251, 340, and 406 a winner counting overtime,
# extra innings, a super over, and penalties; 30001 an esports match winner.
# Draw no bet (11), halves, periods, and maps have types of their own.
# Format: Dict of platform market type id to normalized market identifier.
RESULT_MARKET_BY_TYPE = {
    1: MARKET_1X2,
    186: MARKET_MONEYLINE,
    219: MARKET_MONEYLINE,
    251: MARKET_MONEYLINE,
    340: MARKET_MONEYLINE,
    406: MARKET_MONEYLINE,
    30001: MARKET_MONEYLINE,
}

# What: Odd types each normalized market must price, in selection order.
# Business rule: A market missing an outcome, or holding another one, is not a
# usable result.
# Format: Dict of normalized market identifier to platform odd type ids.
ODD_TYPES_BY_MARKET = {
    MARKET_1X2: (HOME_ODD_TYPE, DRAW_ODD_TYPE, AWAY_ODD_TYPE),
    MARKET_MONEYLINE: (HOME_ODD_TYPE, AWAY_ODD_TYPE),
}

# What: Start of a market specifier that only counts the outcomes.
# Business rule: Any other specifier is a line, a period, or a map, so the
# market is not the result of the whole match.
# Format: Prefix of the platform's ``sv`` field, as in ``way:three|three``.
OUTCOME_COUNT_SPECIFIER = "way:"


def result_market(market: dict[str, Any]) -> str | None:
    """
    Name the full-match result a platform market settles.

    Parameters
    ----------
    market : dict[str, Any]
        Market document of the platform.

    Returns
    -------
    str | None
        Normalized market identifier, or None for any other market.
    """
    specifier = market.get("sv")
    if specifier and not str(specifier).startswith(OUTCOME_COUNT_SPECIFIER):
        return None
    return RESULT_MARKET_BY_TYPE.get(market.get("typeId"))


def market_odd_ids(market: dict[str, Any]) -> Iterator[Any]:
    """
    List the odds of a market, whichever document it comes from.

    Parameters
    ----------
    market : dict[str, Any]
        Market document of an event list or of a match page.

    Returns
    -------
    Iterator[Any]
        Platform odd ids.

    Note
    ----
    Event lists give the ids directly; match pages group them by column.
    """
    yield from market.get("oddIds") or []
    for column in market.get("desktopOddIds") or []:
        yield from column
