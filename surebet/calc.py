"""Pure financial functions for arbitrage sizing and evaluation.

Two layers:

1. **Arbitrage core** — implied probability, effective odds after commission,
   detection, and proportional stake sizing.
2. **Financial layer** — annualized return and present value, so an arbitrage
   is judged on return per unit of *time*, not just on its raw margin.

Every function is pure and uses ``Decimal``. No I/O.
"""

from __future__ import annotations

from decimal import Decimal, getcontext
from typing import Iterable, Mapping, Sequence

from .models import FinancialResult, Leg, StakedLeg

getcontext().prec = 28

_ONE = Decimal(1)
_ZERO = Decimal(0)
_CENT = Decimal("0.01")
_STAKE_STEP = Decimal("0.1")
_DAYS_PER_YEAR = Decimal(365)


def _q(value: Decimal, places: str = "0.0001") -> Decimal:
    """Round to a fixed number of decimals for stable, readable output."""
    return value.quantize(Decimal(places))


# --------------------------------------------------------------------------
# 1 · Arbitrage core
# --------------------------------------------------------------------------
def implied_probability(odds: Decimal) -> Decimal:
    """Break-even probability implied by decimal ``odds`` (``1 / odds``)."""
    if odds <= _ONE:
        raise ValueError(f"Decimal odds must be greater than 1, got {odds}")
    return _ONE / odds


def effective_odds(odds: Decimal, commission: Decimal = _ZERO) -> Decimal:
    """Odds after commission on net winnings (exchange style).

    The stake is returned intact; the commission bites only the winnings, so
    ``eff = 1 + (odds - 1) * (1 - commission)``.
    """
    if odds <= _ONE:
        raise ValueError(f"Decimal odds must be greater than 1, got {odds}")
    if not (_ZERO <= commission < _ONE):
        raise ValueError(f"Commission must be in [0, 1), got {commission}")
    return _ONE + (odds - _ONE) * (_ONE - commission)


def implied_probability_sum(legs: Iterable[Leg]) -> Decimal:
    """Sum of implied probabilities using odds net of commission.

    A value below ``1`` means the market is mispriced in our favour.
    """
    total = _ZERO
    for leg in legs:
        total += _ONE / effective_odds(leg.odds, leg.commission)
    return total


def is_arbitrage(legs: Iterable[Leg]) -> bool:
    """True when the commission-adjusted implied probabilities sum below 1."""
    return implied_probability_sum(legs) < _ONE


def arbitrage_roi(legs: Iterable[Leg]) -> Decimal:
    """Return on stake locked into the arbitrage, before time and funding.

    ``roi = 1 / S - 1`` where ``S`` is the effective implied-probability sum.
    Positive for an arbitrage, negative once commission overwhelms the edge.
    """
    total = implied_probability_sum(legs)
    if total <= _ZERO:
        raise ValueError("Implied probability sum must be positive")
    return _ONE / total - _ONE


def size_stake(legs: Sequence[Leg], total_stake: Decimal) -> tuple[StakedLeg, ...]:
    """Split ``total_stake`` proportionally so every outcome pays the same.

    The share of leg *i* is ``(1 / eff_i) / S``. If a leg has a ``max_stake``
    limit, ``total_stake`` is reduced to the tightest limit so no stake exceeds
    it; equality of payouts across outcomes is preserved.
    """
    if total_stake <= _ZERO:
        raise ValueError(f"Total stake must be positive, got {total_stake}")
    if not legs:
        raise ValueError("At least one leg is required to size a stake")

    total_prob = implied_probability_sum(legs)
    shares: list[Decimal] = [
        (_ONE / effective_odds(leg.odds, leg.commission)) / total_prob for leg in legs
    ]

    # Respect per-leg limits by scaling the whole basket down.
    for leg, share in zip(legs, shares, strict=True):
        if leg.max_stake is not None and share > _ZERO:
            allowed_total = leg.max_stake / share
            if allowed_total < total_stake:
                total_stake = allowed_total

    staked: list[StakedLeg] = []
    for leg, share in zip(legs, shares, strict=True):
        stake = (total_stake * share).quantize(_CENT)
        staked.append(
            StakedLeg(
                selection=leg.selection,
                odds=leg.odds,
                commission=leg.commission,
                stake=stake,
                max_stake=leg.max_stake,
            )
        )
    return tuple(staked)


def rounded_stakes(
    odds: Mapping[str, Decimal], total_stake: Decimal
) -> tuple[dict[str, Decimal], Decimal]:
    """Split ``total_stake`` into stakes with at most one decimal.

    Returns the stake per selection and the guaranteed payout, i.e. the payout
    of the worst outcome. Stakes always add up to ``total_stake``: it is handed
    out in steps of 0.1, each to the outcome paying least so far, which gives
    the highest guaranteed payout. Rounding the exact stakes would not.
    """
    if total_stake <= _ZERO or total_stake % _STAKE_STEP != _ZERO:
        raise ValueError(f"Total stake must be a positive multiple of 0.1, got {total_stake}")
    if not odds:
        raise ValueError("At least one selection is required to size a stake")

    stakes = dict.fromkeys(odds, _ZERO)
    for _ in range(int(total_stake / _STAKE_STEP)):
        worst = min(odds, key=lambda selection: stakes[selection] * odds[selection])
        stakes[worst] += _STAKE_STEP
    return stakes, min(stakes[selection] * odds[selection] for selection in odds)


# --------------------------------------------------------------------------
# 2 · Financial layer (time value of money)
# --------------------------------------------------------------------------
def annualized_effective(roi: Decimal, holding_days: Decimal) -> Decimal:
    """Compound the ``roi`` earned over ``holding_days`` to a 365-day year.

    ``(1 + roi) ** (365 / days) - 1``, computed with ``Decimal`` logs/exps so
    the result never goes through ``float``.
    """
    if holding_days <= _ZERO:
        raise ValueError(f"Holding days must be positive, got {holding_days}")
    if roi <= Decimal(-1):
        raise ValueError(f"ROI must be greater than -100%, got {roi}")
    periods = _DAYS_PER_YEAR / holding_days
    return ((_ONE + roi).ln() * periods).exp() - _ONE


def value_over_time(
    *,
    profit: Decimal,
    capital: Decimal,
    holding_days: Decimal,
    funding_rate: Decimal = Decimal("0.03"),
) -> dict[str, Decimal]:
    """Value a settled profit against the time the capital was tied up.

    ``funding_rate`` is the annual return the same capital could earn
    elsewhere (the opportunity cost). ``days=0`` means the money was never
    really committed, so annualization is reported as zero.
    """
    if holding_days < _ZERO:
        raise ValueError(f"Holding days cannot be negative, got {holding_days}")
    if capital < _ZERO:
        raise ValueError(f"Capital cannot be negative, got {capital}")
    if funding_rate <= Decimal(-1):
        raise ValueError(f"Funding rate must be greater than -100%, got {funding_rate}")

    if capital > _ZERO:
        roi = profit / capital
    else:
        roi = _ZERO

    if holding_days > _ZERO:
        growth = ((_ONE + funding_rate).ln() * (holding_days / _DAYS_PER_YEAR)).exp()
        funding_cost = capital * (growth - _ONE)
        discount = ((-(_ONE + funding_rate).ln()) * (holding_days / _DAYS_PER_YEAR)).exp()
        npv = (capital + profit) * discount - capital
        annualized_eff = annualized_effective(roi, holding_days)
        annualized_simple = roi * (_DAYS_PER_YEAR / holding_days)
    else:
        funding_cost = _ZERO
        npv = profit
        annualized_eff = _ZERO
        annualized_simple = _ZERO

    return {
        "total_stake": capital,
        "profit": profit,
        "roi": roi,
        "holding_days": holding_days,
        "annualized_simple": annualized_simple,
        "annualized_effective": annualized_eff,
        "funding_rate": funding_rate,
        "funding_cost": funding_cost,
        "net_profit": profit - funding_cost,
        "npv": npv,
    }


def evaluate_financial(
    legs: Sequence[Leg],
    *,
    total_stake: Decimal,
    holding_days: Decimal,
    funding_rate: Decimal = Decimal("0.03"),
) -> FinancialResult:
    """Size an arbitrage and value it over the holding period in one call.

    ``holding_days`` is the time the capital is tied up, normally captured as
    the gap between now and the earliest event start across the legs.
    """
    staked = size_stake(legs, total_stake)
    capital = sum((leg.stake for leg in staked), _ZERO)

    pays = [leg.net_payout for leg in staked]
    worst_net_payout = min(pays)
    profit = worst_net_payout - capital

    values = value_over_time(
        profit=profit,
        capital=capital,
        holding_days=holding_days,
        funding_rate=funding_rate,
    )

    return FinancialResult(
        total_stake=capital,
        legs=staked,
        worst_net_payout=worst_net_payout,
        profit=profit,
        roi=values["roi"],
        holding_days=holding_days,
        annualized_simple=values["annualized_simple"],
        annualized_effective=values["annualized_effective"],
        funding_rate=funding_rate,
        funding_cost=values["funding_cost"],
        net_profit=values["net_profit"],
        npv=values["npv"],
    )
