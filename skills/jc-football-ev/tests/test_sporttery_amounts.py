"""Money scenarios: base bets must sum to the stake, and no scenario is the truth."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import sporttery_amounts as amounts
finally:
    sys.path.pop(0)


# The real 11-27 高进球 ticket: 002 3球 @3.65 and 4球 @4.00, poster 1000元 → 1900元.
HIGH_GOALS = [{"sp_product": 3.65}, {"sp_product": 4.00}]


class SplitTests(unittest.TestCase):
    def test_base_bet_amounts_must_sum_to_the_total(self):
        self.assertEqual(amounts.validate_split(2, 4), [2, 2])
        self.assertEqual(amounts.validate_split([2.0, 2.0], 4), [2, 2])
        with self.assertRaisesRegex(ValueError, "各基础注金额之和必须等于方案总本金"):
            amounts.validate_split([2.0, 1.5], 4)

    def test_an_sp_is_never_mistaken_for_a_stake(self):
        # 3.65 + 4.00 = 7.65 is two odds added together, a classic 3650/4000 slip.
        with self.assertRaises(ValueError):
            amounts.validate_split([3.65, 4.00], 4)

    def test_total_must_divide_into_whole_base_bets(self):
        with self.assertRaises(ValueError):
            amounts.validate_split(3, 4)

    def test_money_must_be_whole_cents_and_positive(self):
        for bad in (0, -2, 2.005, float("nan"), float("inf"), True):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                amounts.validate_split([bad], 4)

    def test_zero_or_negative_base_bet_rejected(self):
        with self.assertRaises(ValueError):
            amounts.validate_split([0, 4], 4)


class EqualStakeTests(unittest.TestCase):
    def test_equal_stake_on_the_real_1000_yuan_two_choice_ticket(self):
        scenario = amounts.equal_stake(HIGH_GOALS, 1000)
        self.assertEqual([r["stake_yuan"] for r in scenario["rows"]], [500, 500])
        self.assertEqual([r["return_if_this_wins_yuan"] for r in scenario["rows"]], [1825, 2000])
        self.assertEqual(scenario["total_yuan"], 1000)
        self.assertEqual(scenario["best_case_return_yuan"], 2000)
        self.assertEqual(scenario["worst_win_return_yuan"], 1825)
        self.assertFalse(scenario["split_known"])
        self.assertEqual(scenario["assumption"], amounts.EQUAL_STAKE)

    def test_equal_stake_returns_are_not_the_posters_1900(self):
        scenario = amounts.equal_stake(HIGH_GOALS, 1000)
        self.assertNotIn(1900, [r["return_if_this_wins_yuan"] for r in scenario["rows"]])

    def test_component_count_must_match_the_split(self):
        # 4元 cannot fund three 2元 base bets, so the split cannot be invented.
        with self.assertRaisesRegex(ValueError, "too small|not divisible"):
            amounts.equal_stake([{"sp_product": 3.65}, {"sp_product": 4.0},
                                 {"sp_product": 2.1}], 4)


class EqualReturnTests(unittest.TestCase):
    def test_dutch_split_matches_the_haircut_figure(self):
        scenario = amounts.equal_return(HIGH_GOALS, 1000)
        stakes = [r["stake_yuan"] for r in scenario["rows"]]
        self.assertEqual(round(sum(stakes), 2), 1000)
        self.assertAlmostEqual(stakes[0] / 1000, 0.523, places=3)
        self.assertAlmostEqual(stakes[1] / 1000, 0.477, places=3)
        self.assertAlmostEqual(scenario["best_case_return_yuan"], 1908.5, places=2)
        self.assertNotEqual(scenario["best_case_return_yuan"], 1900)

    def test_every_base_bet_pays_the_same_in_equal_return(self):
        scenario = amounts.equal_return(HIGH_GOALS, 1000)
        self.assertEqual({r["return_if_this_wins_yuan"] for r in scenario["rows"]},
                         {scenario["best_case_return_yuan"]})

    def test_rounding_never_loses_a_cent(self):
        for total, components in ((1000, HIGH_GOALS),
                                  (7, [{"sp_product": 1.1}, {"sp_product": 2.3}, {"sp_product": 4.9}]),
                                  (3, [{"sp_product": 1.01}, {"sp_product": 99.0}])):
            with self.subTest(total=total):
                scenario = amounts.equal_return(components, total)
                cents = sum(round(r["stake_yuan"] * 100) for r in scenario["rows"])
                self.assertEqual(cents, total * 100)

    def test_equal_return_flags_that_it_cannot_verify_exclusivity(self):
        self.assertIn("不验证互斥", amounts.equal_return(HIGH_GOALS, 1000)["assumption_note"])


class DisclosureTests(unittest.TestCase):
    def test_both_scenarios_are_offered_and_named_as_assumptions(self):
        scenarios = amounts.unknown_split_scenarios(HIGH_GOALS, 1000)
        self.assertEqual([s["scenario"] for s in scenarios], [amounts.EQUAL_STAKE, amounts.EQUAL_RETURN])
        self.assertTrue(all(not s["split_known"] for s in scenarios))
        self.assertTrue(all(s["assumption"] for s in scenarios))

    def test_description_refuses_to_call_a_scenario_the_real_payout(self):
        text = "\n".join(amounts.describe(amounts.unknown_split_scenarios(HIGH_GOALS, 1000)))
        self.assertIn("都不是票面真实条件返奖", text)
        self.assertIn("等额情景", text)
        self.assertIn("等返奖情景", text)


class ExpectedAmountTests(unittest.TestCase):
    def test_gross_is_stake_times_one_plus_ev(self):
        value = amounts.expected_amounts(4, -0.22992494278178477)
        self.assertAlmostEqual(value["expected_gross_yuan"], 3.08, places=2)
        self.assertAlmostEqual(value["expected_net_yuan"], -0.92, places=2)

    def test_negative_net_never_becomes_a_negative_gross(self):
        value = amounts.expected_amounts(2, -0.532)
        self.assertEqual(value["expected_gross_yuan"], round(2 * (1 - 0.532), 2))
        self.assertGreater(value["expected_gross_yuan"], 0)
        self.assertLess(value["expected_net_yuan"], 0)

    def test_a_gross_that_would_go_negative_raises(self):
        # exactly -100% leaves a zero gross: still a number, still not negative
        self.assertEqual(amounts.expected_amounts(2, -1.0)["expected_gross_yuan"], 0.0)
        with self.assertRaisesRegex(ValueError, "期望总返奖不得为负"):
            amounts.expected_amounts(2, -1.5)
        with self.assertRaisesRegex(ValueError, "期望总返奖不得为负"):
            amounts.expected_amounts(2, -3)

    def test_ev_must_be_a_finite_number(self):
        for bad in (True, None, "0.1", float("nan"), float("inf")):
            with self.subTest(ev=bad), self.assertRaises(ValueError):
                amounts.expected_amounts(2, bad)


if __name__ == "__main__":
    unittest.main()
