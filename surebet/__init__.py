"""Surebet Scanner: arbitrage sizing and time-value-aware evaluation.

Public API (from ``surebet.calc``):

- :func:`implied_probability`
- :func:`implied_probability_sum`
- :func:`is_arbitrage`
- :func:`arbitrage_roi`
- :func:`size_stake`
- :func:`rounded_stakes`
- :func:`value_over_time`
- :func:`evaluate_financial`
- :func:`annualized_effective`
"""

from . import calc
from .models import FinancialResult, Leg, StakedLeg

__all__ = ["calc", "FinancialResult", "Leg", "StakedLeg"]
