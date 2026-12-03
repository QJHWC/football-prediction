"""Pin the rules the user confirmed on 2026-12-02.

Each test here corresponds to one permanent decision. If any of them starts
failing, a later change has silently re-opened a question the user closed.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sporttery_amounts as amounts  # noqa: E402
import sporttery_local as local  # noqa: E402
import sporttery_skip_streaks as streaks  # noqa: E402


class PlayTypeFromSelectionTests(unittest.TestCase):
    """Rule 1: a poster title never decides the play; the option text does."""

    def test_bare_sheng_under_banquanchang_title_is_spf(self):
        """`010胜` under a 半全场 header must resolve to SPF 主胜, not BQC."""
        play, outcome, line = local.canonical_selection({"play": "胜", "outcome": "胜"})
        self.assertEqual(play, "SPF")
        self.assertEqual(outcome, "主胜")
        self.assertEqual(line, 0)

    def test_play_is_inferred_from_a_bare_option(self):
        """With no declared play at all, the option text still decides."""
        self.assertEqual(local.canonical_selection({"outcome": "胜"})[0], "SPF")
        self.assertEqual(local.canonical_selection({"outcome": "胜胜"})[0], "BQC")
        self.assertEqual(local.canonical_selection({"outcome": "平平"})[0], "BQC")
        self.assertEqual(local.canonical_selection({"outcome": "让平", "handicap": 1})[0],
                         "RQSPF")

    def test_unknown_option_text_is_refused_rather_than_guessed(self):
        with self.assertRaises(ValueError):
            local.canonical_selection({"outcome": "随便写"})

    def test_shengsheng_under_danguan_title_is_bqc(self):
        """`006胜胜` under a 单关 header must resolve to BQC 胜胜."""
        play, outcome, line = local.canonical_selection({"play": "BQC", "outcome": "胜胜"})
        self.assertEqual(play, "BQC")
        self.assertEqual(outcome, "胜胜")

    def test_all_nine_bqc_combinations_are_valid(self):
        for label in ("胜胜", "胜平", "胜负", "平胜", "平平", "平负",
                      "负胜", "负平", "负负"):
            play, outcome, _ = local.canonical_selection({"play": "BQC", "outcome": label})
            self.assertEqual((play, outcome), ("BQC", label))

    def test_rangshou_requires_an_integer_handicap(self):
        play, outcome, line = local.canonical_selection(
            {"play": "RQSPF", "outcome": "让胜", "handicap": -1})
        self.assertEqual((play, outcome, line), ("RQSPF", "让胜", -1))

    def test_bare_sheng_cannot_be_smuggled_into_bqc(self):
        with self.assertRaises(ValueError):
            local.canonical_selection({"play": "BQC", "outcome": "胜"})


class SameMatchMultiPickTests(unittest.TestCase):
    """Rule 2: several picks after one match id belong to that match."""

    def test_two_spf_picks_on_one_match_are_separate_options(self):
        flat = local.canonical_selection({"play": "SPF", "outcome": "平"})
        away = local.canonical_selection({"play": "SPF", "outcome": "负"})
        self.assertEqual(flat, ("SPF", "平", 0))
        self.assertEqual(away, ("SPF", "客胜", 0))
        self.assertNotEqual(flat, away)

    def test_rqspf_and_zjq_on_one_match_are_different_plays(self):
        rq = local.canonical_selection({"play": "RQSPF", "outcome": "让平", "handicap": 1})
        zjq = local.canonical_selection({"play": "ZJQ", "outcome": "2"})
        self.assertEqual(rq[0], "RQSPF")
        self.assertEqual(zjq[0], "ZJQ")
        # Different play families: a hit in one says nothing about the other.
        self.assertNotEqual(rq[0], zjq[0])


class EqualStakeIsConfirmedTests(unittest.TestCase):
    """Rule 3: the user's split is even, and that is now a fact, not a guess."""

    def components(self, sps):
        return [{"sp_product": sp} for sp in sps]

    def test_two_choices_split_500_each(self):
        row = amounts.equal_stake(self.components([3.10, 3.45]), 1000, user_confirmed=True)
        self.assertEqual(row["scenario"], amounts.USER_CONFIRMED_EQUAL_STAKE)
        self.assertEqual([r["stake_yuan"] for r in row["rows"]], [500.0, 500.0])
        self.assertEqual(row["total_yuan"], 1000.0)

    def test_three_choices_split_evenly(self):
        row = amounts.equal_stake(self.components([4.90, 6.20, 5.50]), 1000, user_confirmed=True)
        self.assertEqual(len(row["rows"]), 3)
        self.assertAlmostEqual(sum(r["stake_yuan"] for r in row["rows"]), 1000.0, places=6)

    def test_four_combination_two_by_one_splits_250(self):
        row = amounts.equal_stake(self.components([4.27, 3.60, 4.27, 3.60]), 1000,
                                  user_confirmed=True)
        self.assertEqual([r["stake_yuan"] for r in row["rows"]], [250.0] * 4)

    def test_unconfirmed_call_keeps_the_hedged_label(self):
        row = amounts.equal_stake(self.components([3.10, 3.45]), 1000)
        self.assertEqual(row["scenario"], amounts.EQUAL_STAKE)

    def test_rows_always_sum_to_the_stake(self):
        row = amounts.equal_stake(self.components([2.0, 3.0, 4.0, 5.0, 6.0, 7.0]), 1000,
                                  user_confirmed=True)
        self.assertAlmostEqual(sum(r["stake_yuan"] for r in row["rows"]), 1000.0, places=6)


class SkipStreakTests(unittest.TestCase):
    """Rule 5: a printed skip counts a streak, and 1+2+3+4 is never 10."""

    def record(self, date, status, skip=None):
        return {"series": "3.0", "record_date": date, "result_status": status,
                "skip_periods": skip}

    def test_increasing_skips_inside_one_streak_count_once(self):
        """Rows 1,2,3,4 across posters are ONE four-period streak, not ten."""
        rows = [self.record(f"2026-11-{d:02d}", "MISS", d - 10) for d in range(11, 15)]
        summary = streaks.summarise(rows)
        entry = summary["by_series"]["3.0"]
        self.assertEqual(entry["confirmed_missing_miss_count"], 0)
        self.assertEqual(entry["observed_miss"], 4)
        self.assertEqual(entry["corrected_settled"], 4)

    def test_single_row_with_printed_four_confirms_three_earlier_misses(self):
        summary = streaks.summarise([self.record("2026-11-28", "MISS", 4)])
        entry = summary["by_series"]["3.0"]
        self.assertEqual(entry["observed_miss"], 1)
        self.assertEqual(entry["confirmed_missing_miss_count"], 3)
        self.assertEqual(entry["corrected_settled"], 4)

    def test_a_hit_closes_the_streak(self):
        rows = [self.record("2026-11-01", "MISS", 2),
                self.record("2026-11-02", "HIT", 0),
                self.record("2026-11-03", "MISS", 1)]
        summary = streaks.summarise(rows)
        entry = summary["by_series"]["3.0"]
        self.assertEqual(entry["streak_count"], 2)
        self.assertEqual(entry["confirmed_missing_miss_count"], 1)
        self.assertEqual(entry["corrected_settled"], 4)

    def test_reprints_do_not_duplicate_confirmed_misses(self):
        """Reading the same poster twice must not double the missing count."""
        once = [self.record("2026-11-01", "MISS", 1),
                self.record("2026-11-02", "MISS", 2),
                self.record("2026-11-03", "MISS", 3)]
        twice = once + [dict(r) for r in once]
        first = streaks.summarise(once)["by_series"]["3.0"]
        second = streaks.summarise(twice)["by_series"]["3.0"]
        self.assertEqual(first["confirmed_missing_miss_count"],
                         second["confirmed_missing_miss_count"])

    def test_pending_rows_are_not_counted(self):
        rows = [self.record("2026-11-01", "MISS", 1),
                self.record("2026-11-02", "PENDING")]
        entry = streaks.summarise(rows)["by_series"]["3.0"]
        self.assertEqual(entry["observed_records"], 1)
        self.assertEqual(entry["observed_pending"], 1)

    def test_corrected_rate_never_equals_a_sum_of_printed_numbers(self):
        """The retired V3.2 shortcut (1+2+3+4) must not reappear."""
        rows = [self.record(f"2026-11-{d:02d}", "MISS", d - 10) for d in range(11, 15)]
        entry = streaks.summarise(rows)["by_series"]["3.0"]
        self.assertNotEqual(entry["corrected_settled"], 3 + entry["observed_miss"] + 6)
        self.assertEqual(entry["corrected_settled"], 4)


class ReferenceAmountTests(unittest.TestCase):
    """Rule 4: poster reference, official SP scenario and locked ticket never merge."""

    def test_expected_amounts_matches_principal_times_one_plus_ev(self):
        row = amounts.expected_amounts(1000, -0.143158)
        self.assertAlmostEqual(row["expected_gross_yuan"], 1000 * (1 - 0.143158), places=2)
        self.assertAlmostEqual(row["expected_net_yuan"], 1000 * -0.143158, places=2)
        self.assertGreaterEqual(row["expected_gross_yuan"], 0)

    def test_negative_expected_gross_is_refused(self):
        with self.assertRaises(ValueError):
            amounts.expected_amounts(1000, -1.5)


if __name__ == "__main__":
    unittest.main()
