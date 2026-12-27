"""Hand-checked cases for the arbitrage and financial calculator."""

from __future__ import annotations

import unittest
from decimal import Decimal

from surebet.calc import (
    annualized_effective,
    arbitrage_roi,
    effective_odds,
    evaluate_financial,
    implied_probability,
    implied_probability_sum,
    rounded_stakes,
    is_arbitrage,
    size_stake,
    value_over_time,
)
from surebet.models import Leg


class ArbitrageCoreTests(unittest.TestCase):
    def test_implied_probability_is_one_over_odds(self) -> None:
        self.assertEqual(implied_probability(Decimal("2.00")), Decimal("0.5"))
        self.assertEqual(implied_probability(Decimal("4.00")), Decimal("0.25"))

    def test_implied_probability_rejects_odds_at_or_below_one(self) -> None:
        with self.assertRaises(ValueError):
            implied_probability(Decimal("1.00"))

    def test_effective_odds_charges_commission_on_winnings_only(self) -> None:
        # 5% of the 1.05 of winnings behind 2.05 -> 1 + 1.05 * 0.95 = 1.9975.
        self.assertEqual(
            effective_odds(Decimal("2.05"), Decimal("0.05")), Decimal("1.9975")
        )
        self.assertEqual(effective_odds(Decimal("2.05")), Decimal("2.05"))

    def test_plain_arbitrage_has_positive_roi(self) -> None:
        legs = [Leg("home", Decimal("2.10")), Leg("away", Decimal("2.10"))]
        self.assertEqual(implied_probability_sum(legs), Decimal("0.9523809523809523809523809524"))
        self.assertTrue(is_arbitrage(legs))
        self.assertEqual(arbitrage_roi(legs), Decimal("0.05"))

    def test_commission_turns_surebet_into_loss(self) -> None:
        # 1/2.05 + 1/2.05 = 0.9756 < 1 (a surebet)...
        raw = [Leg("home", Decimal("2.05")), Leg("away", Decimal("2.05"))]
        self.assertTrue(is_arbitrage(raw))
        # ...but 5% commission on winnings pushes the effective sum above 1.
        net = [
            Leg("home", Decimal("2.05"), commission=Decimal("0.05")),
            Leg("away", Decimal("2.05"), commission=Decimal("0.05")),
        ]
        self.assertFalse(is_arbitrage(net))
        self.assertLess(arbitrage_roi(net), Decimal("0"))

    def test_size_stake_splits_proportionally_and_pays_equally(self) -> None:
        legs = [Leg("home", Decimal("2.10")), Leg("away", Decimal("2.10"))]
        staked = size_stake(legs, Decimal("1000"))
        self.assertEqual([leg.stake for leg in staked], [Decimal("500.00"), Decimal("500.00")])
        self.assertEqual([leg.net_payout for leg in staked], [Decimal("1050.00")] * 2)

    def test_rounded_stakes_match_exhaustive_search(self) -> None:
        total = Decimal("10")
        for prices in (("2.28", "3.5", "4.30"), ("1.05", "15", "41"), ("2.1", "3.333", "5.5")):
            odds = dict(zip(("home", "draw", "away"), map(Decimal, prices)))
            stakes, payout = rounded_stakes(odds, total)
            self.assertEqual(sum(stakes.values()), total)
            self.assertTrue(all(stake % Decimal("0.1") == 0 for stake in stakes.values()))
            best = max(
                min(Decimal(h) * odds["home"], Decimal(d) * odds["draw"],
                    Decimal(100 - h - d) * odds["away"]) / 10
                for h in range(101) for d in range(101 - h)
            )
            self.assertEqual(payout, best)

    def test_size_stake_respects_max_stake_limit(self) -> None:
        legs = [
            Leg("home", Decimal("2.10"), max_stake=Decimal("400")),
            Leg("away", Decimal("2.10")),
        ]
        staked = size_stake(legs, Decimal("1000"))
        # 800 total keeps the limited leg at 400; payouts still match.
        self.assertEqual([leg.stake for leg in staked], [Decimal("400.00"), Decimal("400.00")])
        self.assertEqual(staked[0].net_payout, staked[1].net_payout)


class FinancialLayerTests(unittest.TestCase):
    def test_annualized_effective_matches_hand_math(self) -> None:
        # 1.2% over 2.5 days -> 1.012 ** 146 - 1.
        value = annualized_effective(Decimal("0.012"), Decimal("2.5"))
        self.assertAlmostEqual(float(value), 4.706302959774165, places=9)

    def test_annualized_effective_rejects_non_positive_days(self) -> None:
        with self.assertRaises(ValueError):
            annualized_effective(Decimal("0.01"), Decimal("0"))

    def test_value_over_time_charges_opportunity_cost(self) -> None:
        values = value_over_time(
            profit=Decimal("12"),
            capital=Decimal("1000"),
            holding_days=Decimal("2.5"),
            funding_rate=Decimal("0.03"),
        )
        self.assertEqual(values["roi"], Decimal("0.012"))
        # 1000 * (1.03 ** (2.5/365) - 1) ~= 0.2025 EUR of opportunity cost.
        self.assertAlmostEqual(float(values["funding_cost"]), 0.202478, places=5)
        self.assertAlmostEqual(float(values["net_profit"]), 11.797522, places=4)
        self.assertAlmostEqual(float(values["npv"]), 11.795134, places=4)

    def test_value_over_time_same_day_has_no_annualization(self) -> None:
        values = value_over_time(
            profit=Decimal("5"),
            capital=Decimal("500"),
            holding_days=Decimal("0"),
        )
        self.assertEqual(values["annualized_effective"], Decimal("0"))
        self.assertEqual(values["funding_cost"], Decimal("0"))
        self.assertEqual(values["npv"], Decimal("5"))

    def test_evaluate_financial_end_to_end(self) -> None:
        legs = [Leg("home", Decimal("2.10")), Leg("away", Decimal("2.10"))]
        result = evaluate_financial(
            legs,
            total_stake=Decimal("1000"),
            holding_days=Decimal("2.5"),
            funding_rate=Decimal("0.03"),
        )
        self.assertEqual(result.total_stake, Decimal("1000.00"))
        self.assertEqual(result.worst_net_payout, Decimal("1050.00"))
        self.assertEqual(result.profit, Decimal("50.00"))
        self.assertEqual(result.roi, Decimal("0.05"))
        # The 5% gross ROI beats the 3% annual cost of capital by a wide margin.
        self.assertGreater(result.net_profit, Decimal("0"))
        self.assertGreater(result.npv, Decimal("0"))
        self.assertEqual(result.annualized_simple, Decimal("7.30"))
        self.assertAlmostEqual(float(result.annualized_effective), 1239.6168179, places=4)

    def test_evaluate_financial_uses_effective_odds_with_commission(self) -> None:
        legs = [
            Leg("home", Decimal("2.05"), commission=Decimal("0.05")),
            Leg("away", Decimal("2.05"), commission=Decimal("0.05")),
        ]
        result = evaluate_financial(
            legs,
            total_stake=Decimal("1000"),
            holding_days=Decimal("1"),
        )
        # Commission makes the basket lose money, so the profit is negative.
        self.assertLess(result.profit, Decimal("0"))
        self.assertLess(result.roi, Decimal("0"))


if __name__ == "__main__":
    unittest.main()
