#!/usr/bin/env python3
"""Tests for V3.1 identity resolution and point-in-time replay.

These guard the two places where this research could silently produce wrong
numbers rather than an obviously broken one:

1. Fixture identity. A wrong Chinese->English mapping does not crash; it labels a
   match with someone else's score and every downstream statistic inherits the
   error. The tests therefore pin the *refusal* behaviour: ambiguous evidence must
   produce "unresolved", never a best guess.
2. As-of joins. Reading a quote stamped after the decision time is a subtle leak
   that inflates measured skill. The tests pin that the join is `<=` and that
   nothing later is ever used to back-fill.
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import sporttery_replay_identity as identity  # noqa: E402
import sporttery_replay_pit as pit  # noqa: E402


def stamp(day: str, hour: int, minute: int = 0) -> str:
    return f"{day}T{hour:02d}:{minute:02d}:00+08:00"


def quote(at: str, h: str, d: str, a: str, **extra) -> dict:
    row = {"h": h, "d": d, "a": a, "goalLine": ""}
    row.update(extra)
    return {"at": at, "row": row}


def fixture(match_id: int, home: str, away: str, league: str, quotes: list[dict]) -> dict:
    return {"match_id": match_id, "home": home, "away": away,
            "home_id": 1, "away_id": 2, "league": league, "league_id": 1,
            "quotes": {"HAD": quotes}}


class DevigTests(unittest.TestCase):
    def test_devig_sums_to_one(self):
        probs = identity.devig((1.15, 5.65, 12.0))
        self.assertAlmostEqual(sum(probs), 1.0, places=10)

    def test_devig_keeps_ordering(self):
        probs = identity.devig((1.15, 5.65, 12.0))
        self.assertGreater(probs[0], probs[1])
        self.assertGreater(probs[1], probs[2])

    def test_devig_rejects_non_price(self):
        with self.assertRaises(ZeroDivisionError):
            identity.devig((0, 3.0, 4.0))


class DistanceTests(unittest.TestCase):
    def test_identical_prices_have_zero_distance(self):
        self.assertEqual(identity.distance((2.0, 3.4, 3.6), (2.0, 3.4, 3.6)), 0.0)

    def test_different_margins_are_not_distance(self):
        # Same de-vigged market, different overround -> must read as ~0.
        self.assertLess(identity.distance((1.50, 4.00, 6.00), (1.45, 3.85, 5.80)), 0.02)

    def test_unusable_prices_are_infinite(self):
        self.assertEqual(identity.distance(None, (2.0, 3.4, 3.6)), float("inf"))
        self.assertEqual(identity.distance((0, 3.0, 4.0), (2.0, 3.4, 3.6)), float("inf"))
        self.assertEqual(identity.distance((1.001, 900, 900), (1.001, 900, 900)), float("inf"))

    def test_distance_is_symmetric(self):
        a, b = (2.0, 3.4, 3.6), (1.8, 3.5, 4.1)
        self.assertAlmostEqual(identity.distance(a, b), identity.distance(b, a))


class ClosingQuoteTests(unittest.TestCase):
    def test_closing_had_is_last_entry(self):
        match = fixture(1, "A", "B", "英超",
                        [quote(stamp("2025-03-01", 10), "2.00", "3.40", "3.50"),
                         quote(stamp("2025-03-01", 15), "1.90", "3.40", "3.70")])
        self.assertEqual(identity.closing_had(match), (1.90, 3.40, 3.70))

    def test_closing_had_none_without_market(self):
        match = {"match_id": 1, "home": "A", "away": "B", "league": "英超",
                 "quotes": {"TTG": [quote(stamp("2025-03-01", 10), "2", "3", "4")]}}
        self.assertIsNone(identity.closing_had(match))

    def test_closing_had_rejects_malformed_price(self):
        match = fixture(1, "A", "B", "英超", [quote(stamp("2025-03-01", 10), "", "", "")])
        self.assertIsNone(identity.closing_had(match))

    def test_fixture_day_uses_latest_quote(self):
        match = fixture(1, "A", "B", "英超",
                        [quote(stamp("2025-02-28", 10), "2", "3", "4"),
                         quote(stamp("2025-03-01", 20), "2", "3", "4")])
        self.assertEqual(identity.fixture_day(match), "2025-03-01")


class NameMapTests(unittest.TestCase):
    def _pair(self, match_id, cn_home, cn_away, en_home, en_away):
        match = {"match_id": match_id, "home": cn_home, "away": cn_away}
        row = {"home": en_home, "away": en_away}
        return (match, row, 0.01)

    def test_unanimous_votes_are_mapped(self):
        pairs = [self._pair(i, "曼城", "利物浦", "Man City", "Liverpool") for i in range(4)]
        mapping, rejected = identity.derive_name_map(pairs)
        self.assertEqual(mapping["曼城"], "Man City")
        self.assertEqual(mapping["利物浦"], "Liverpool")
        self.assertEqual(rejected, {})

    def test_single_vote_is_not_enough(self):
        pairs = [self._pair(1, "曼城", "利物浦", "Man City", "Liverpool")]
        mapping, rejected = identity.derive_name_map(pairs)
        self.assertEqual(mapping, {})
        self.assertIn("曼城", rejected)
        self.assertEqual(rejected["曼城"]["votes"], 1)

    def test_conflicting_votes_are_rejected_not_guessed(self):
        # 3 votes for one name, 3 for another -> 50% share, below threshold.
        pairs = [self._pair(i, "城", "客", "Man City", "Away") for i in range(3)]
        pairs += [self._pair(i + 10, "城", "客", "Bournemouth", "Away") for i in range(3)]
        mapping, rejected = identity.derive_name_map(pairs)
        self.assertNotIn("城", mapping)
        self.assertIn("城", rejected)
        self.assertLess(rejected["城"]["share"], identity.MIN_SHARE)

    def test_threshold_boundary_accepts_exact_share(self):
        # 9 of 10 = 0.9 exactly, with >= MIN_VOTES
        pairs = [self._pair(i, "甲", "乙", "Right", "Other") for i in range(9)]
        pairs += [self._pair(99, "甲", "乙", "Wrong", "Other")]
        mapping, rejected = identity.derive_name_map(pairs)
        self.assertEqual(mapping.get("甲"), "Right")


class ExactLookupTests(unittest.TestCase):
    def setUp(self):
        self.results = [
            {"date": "2025-03-01", "division": "E0", "home": "Man City",
             "away": "Liverpool", "home_goals": 2, "away_goals": 1,
             "home_goals_ht": 1, "away_goals_ht": 0},
        ]

    def test_exact_day_and_orientation_found(self):
        match = fixture(7, "曼城", "利物浦", "英超",
                        [quote(stamp("2025-03-01", 10), "2", "3", "4")])
        resolved, unresolved = identity.round2_exact(
            {7: match}, self.results, {"曼城": "Man City", "利物浦": "Liverpool"})
        self.assertIn(7, resolved)
        self.assertEqual(resolved[7]["home_goals"], 2)

    def test_reversed_orientation_is_not_matched(self):
        # Chinese order swapped -> must not be claimed by an exact lookup.
        match = fixture(7, "利物浦", "曼城", "英超",
                        [quote(stamp("2025-03-01", 10), "2", "3", "4")])
        resolved, unresolved = identity.round2_exact(
            {7: match}, self.results, {"曼城": "Man City", "利物浦": "Liverpool"})
        self.assertNotIn(7, resolved)
        self.assertEqual(unresolved[7], "no_exact_fixture_that_day")

    def test_wrong_day_is_not_matched(self):
        match = fixture(7, "曼城", "利物浦", "英超",
                        [quote(stamp("2025-03-08", 10), "2", "3", "4")])
        resolved, _ = identity.round2_exact(
            {7: match}, self.results, {"曼城": "Man City", "利物浦": "Liverpool"})
        self.assertNotIn(7, resolved)

    def test_unmapped_name_is_reported(self):
        match = fixture(7, "未知队", "利物浦", "英超",
                        [quote(stamp("2025-03-01", 10), "2", "3", "4")])
        resolved, unresolved = identity.round2_exact(
            {7: match}, self.results, {"利物浦": "Liverpool"})
        self.assertNotIn(7, resolved)
        self.assertEqual(unresolved[7], "name_unmapped")


class SubsetAssignmentTests(unittest.TestCase):
    """Round 1: Sporttery sells a subset of a league round, not the whole round."""

    def _results(self, rows):
        return [{"date": "2025-03-01", "division": "E0", "home": h, "away": a,
                 "odds_1x2_home": ph, "odds_1x2_draw": pd, "odds_1x2_away": pa,
                 "home_goals": 1, "away_goals": 0, "home_goals_ht": 1,
                 "away_goals_ht": 0}
                for h, a, ph, pd, pa in rows]

    def test_subset_is_allowed(self):
        results = self._results([
            ("Man City", "Liverpool", 1.60, 4.20, 5.20),
            ("Everton", "Fulham", 2.50, 3.30, 2.90),
            ("Wolves", "Brentford", 2.80, 3.40, 2.50),
        ])
        matches = {1: fixture(1, "曼城", "利物浦", "英超",
                              [quote(stamp("2025-03-01", 10), "1.55", "4.30", "5.50")])}
        by_div_date = identity.defaultdict(list)
        for row in results:
            by_div_date[(row["division"], row["date"])].append(row)
        pairs, unresolved = identity.round1_assign(
            identity.round1_groups(matches), by_div_date)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][1]["home"], "Man City")
        self.assertEqual(unresolved, {})

    def test_two_near_identical_fixtures_are_rejected_as_ambiguous(self):
        # Both candidates have essentially the same market shape.
        results = self._results([
            ("Away1", "Home1", 3.40, 3.40, 2.00),
            ("Away2", "Home2", 3.40, 3.40, 2.00),
        ])
        matches = {1: fixture(1, "主", "客", "英超",
                              [quote(stamp("2025-03-01", 10), "3.40", "3.40", "2.00")])}
        by_div_date = identity.defaultdict(list)
        for row in results:
            by_div_date[(row["division"], row["date"])].append(row)
        pairs, unresolved = identity.round1_assign(
            identity.round1_groups(matches), by_div_date)
        self.assertEqual(pairs, [])
        self.assertEqual(unresolved[1], "ambiguous_margin")

    def test_no_result_that_day_is_reported(self):
        matches = {1: fixture(1, "曼城", "利物浦", "英超",
                              [quote(stamp("2025-03-01", 10), "1.55", "4.30", "5.50")])}
        pairs, unresolved = identity.round1_assign(
            identity.round1_groups(matches), identity.defaultdict(list))
        self.assertEqual(pairs, [])
        self.assertEqual(unresolved[1], "no_result_same_day")


class AsOfJoinTests(unittest.TestCase):
    """Point-in-time: only quotes stamped <= decision may be read."""

    def setUp(self):
        self.rows = [
            quote(stamp("2025-03-01", 9), "2.10", "3.40", "3.30"),
            quote(stamp("2025-03-01", 12), "2.00", "3.40", "3.50"),
            quote(stamp("2025-03-01", 15), "1.90", "3.45", "3.70"),
            quote(stamp("2025-03-01", 18), "1.80", "3.50", "3.90"),
        ]

    def test_exact_boundary_is_inclusive(self):
        moment = datetime.fromisoformat(stamp("2025-03-01", 15))
        chosen = pit.quote_at(self.rows, moment)
        self.assertEqual(chosen["row"]["h"], "1.90")

    def test_one_second_after_still_sees_that_quote(self):
        moment = datetime.fromisoformat(stamp("2025-03-01", 15)) + timedelta(seconds=1)
        chosen = pit.quote_at(self.rows, moment)
        self.assertEqual(chosen["row"]["h"], "1.90")

    def test_never_reads_a_later_quote(self):
        moment = datetime.fromisoformat(stamp("2025-03-01", 14, 59))
        chosen = pit.quote_at(self.rows, moment)
        self.assertEqual(chosen["row"]["h"], "2.00")

    def test_before_first_quote_returns_none(self):
        moment = datetime.fromisoformat(stamp("2025-03-01", 8))
        self.assertIsNone(pit.quote_at(self.rows, moment))

    def test_no_forward_fill_from_future(self):
        # Decision before any quote must not borrow the opening quote.
        moment = datetime.fromisoformat(stamp("2025-03-01", 8, 30))
        self.assertIsNone(pit.quote_at(self.rows, moment))


class PitRowTests(unittest.TestCase):
    def _match(self):
        return fixture(9, "曼城", "利物浦", "英超", [
            quote(stamp("2025-02-28", 12), "2.20", "3.60", "3.10"),
            quote(stamp("2025-03-01", 14), "2.00", "3.50", "3.60"),
            quote(stamp("2025-03-01", 19), "1.95", "3.50", "3.70"),
        ])

    def _resolved(self):
        return {"home_goals": 2, "away_goals": 1, "home_goals_ht": 1,
                "away_goals_ht": 0, "division": "E0", "date": "2025-03-01"}

    def test_rows_are_emitted_per_offset(self):
        rows = pit.build_rows(self._match(), self._resolved())
        self.assertEqual(len(rows), len(pit.DECISION_OFFSETS_HOURS))

    def test_opening_price_is_stable_across_offsets(self):
        rows = [row for row in pit.build_rows(self._match(), self._resolved())
                if row.get("status") == "ok"]
        openings = {tuple(row["opening_price"]) for row in rows}
        self.assertEqual(len(openings), 1)

    def test_decision_price_gets_older_with_larger_offset(self):
        rows = {row["offset_hours"]: row for row in pit.build_rows(self._match(), self._resolved())
                if row.get("status") == "ok"}
        # offset 0 = the archived close itself (1.95); 24h before sees 2025-02-28 19:00 (2.20)
        self.assertEqual(rows[0.0]["decision_price"][0], 1.95)
        self.assertEqual(rows[24]["decision_price"][0], 2.20)

    def test_zero_offset_equals_closing_quote(self):
        rows = {row["offset_hours"]: row for row in pit.build_rows(self._match(), self._resolved())
                if row.get("status") == "ok"}
        match = self._match()
        last = match["quotes"]["HAD"][-1]["row"]
        self.assertEqual(tuple(rows[0.0]["decision_price"]),
                         (float(last["h"]), float(last["d"]), float(last["a"])))

    def test_result_label_matches_score(self):
        rows = [row for row in pit.build_rows(self._match(), self._resolved())
                if row.get("status") == "ok"]
        self.assertTrue(all(row["result"] == "H" for row in rows))

    def test_missing_quotes_are_marked_not_filled(self):
        rows = pit.build_rows(self._match(), self._resolved())
        ok = [row for row in rows if row.get("status") == "ok"]
        self.assertTrue(all(set(row["pools_missing"]) == {"HHAD", "TTG", "HAFU", "CRS"}
                            for row in ok))

    def test_missing_decision_quote_is_reported(self):
        match = fixture(9, "A", "B", "英超", [quote(stamp("2025-03-01", 19), "2", "3", "4")])
        rows = pit.build_rows(match, self._resolved())
        statuses = {row.get("status") for row in rows}
        self.assertIn("no_quote_at_decision", statuses)


class MetricTests(unittest.TestCase):
    def test_log_loss_of_uniform_three_way(self):
        import math
        import sporttery_replay_baseline as baseline
        probs = [{"H": 1 / 3, "D": 1 / 3, "A": 1 / 3}]
        self.assertAlmostEqual(baseline.log_loss(probs, ["H"]), math.log(3), places=10)

    def test_perfect_prediction_scores_zero(self):
        import sporttery_replay_baseline as baseline
        probs = [{"H": 1.0, "D": 0.0, "A": 0.0}]
        self.assertLess(baseline.log_loss(probs, ["H"]), 1e-9)
        self.assertLess(baseline.brier(probs, ["H"]), 1e-9)
        self.assertLess(baseline.rps(probs, ["H"]), 1e-9)

    def test_accuracy_uses_argmax(self):
        import sporttery_replay_baseline as baseline
        probs = [{"H": 0.5, "D": 0.3, "A": 0.2}, {"H": 0.2, "D": 0.3, "A": 0.5}]
        self.assertEqual(baseline.accuracy(probs, ["H", "H"]), 0.5)

    def test_ece_zero_when_calibrated(self):
        import sporttery_replay_baseline as baseline
        # 50% predicted, exactly 50% observed over many identical rows.
        probs = [{"H": 0.5, "D": 0.25, "A": 0.25} for _ in range(100)]
        actual = ["H"] * 50 + ["D"] * 25 + ["A"] * 25
        self.assertLess(baseline.ece(probs, actual, bins=2), 0.05)

    def test_cluster_bootstrap_resamples_days(self):
        import sporttery_replay_baseline as baseline
        rows = [{"date": f"d{i%5}", "v": i} for i in range(50)]
        lo, hi = baseline.cluster_bootstrap(rows, lambda s: sum(r["v"] for r in s) / len(s),
                                            rounds=50)
        self.assertIsNotNone(lo)
        self.assertLessEqual(lo, hi)

    def test_spearman_needs_enough_points(self):
        import sporttery_replay_baseline as baseline
        self.assertIsNone(baseline.spearman([1, 2], [1, 2]))
        self.assertAlmostEqual(baseline.spearman([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]), 1.0, places=6)

    def test_spearman_detects_inversion(self):
        import sporttery_replay_baseline as baseline
        self.assertAlmostEqual(baseline.spearman([1, 2, 3, 4, 5], [5, 4, 3, 2, 1]), -1.0, places=6)


if __name__ == "__main__":
    unittest.main()
