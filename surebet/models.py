"""Typed records for arbitrage sizing and financial evaluation.

Pure data only: no I/O, no I/O-driven logic. Every money and odds value is a
``Decimal`` so cents and price precision survive across the whole pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class Leg:
    """One priced selection we can back.

    ``commission`` is charged on net winnings (exchange style), not on the
    stake handled. ``max_stake`` is the largest amount the venue accepts for
    this selection, if known.
    """

    selection: str
    odds: Decimal
    commission: Decimal = Decimal("0")
    max_stake: Decimal | None = None


@dataclass(frozen=True, slots=True)
class StakedLeg:
    """A leg after sizing: how much to stake and what it returns.

    ``net_payout`` is the money on hand if this selection wins, after
    commission is taken from the winnings. ``gross_return`` is what the venue
    pays before commission (``stake * odds``).
    """

    selection: str
    odds: Decimal
    commission: Decimal
    stake: Decimal
    max_stake: Decimal | None = None

    @property
    def effective_odds(self) -> Decimal:
        return _ONE + (self.odds - _ONE) * (_ONE - self.commission)

    @property
    def net_payout(self) -> Decimal:
        return self.stake * self.effective_odds

    @property
    def gross_return(self) -> Decimal:
        return self.stake * self.odds


@dataclass(frozen=True, slots=True)
class FinancialResult:
    """Outcome of a sized arbitrage, valued over the holding period.

    ``roi`` is the return on the capital actually tied up. The annualized
    figures scale that ROI to a year; ``funding_cost`` is what the tied-up
    capital would have earned at ``funding_rate`` over the same period.
    ``net_profit`` is the profit after that opportunity cost, and ``npv`` is
    the net present value of the whole cash flow at ``funding_rate``.
    """

    total_stake: Decimal
    legs: tuple[StakedLeg, ...]
    worst_net_payout: Decimal
    profit: Decimal
    roi: Decimal
    holding_days: Decimal
    annualized_simple: Decimal
    annualized_effective: Decimal
    funding_rate: Decimal
    funding_cost: Decimal
    net_profit: Decimal
    npv: Decimal
