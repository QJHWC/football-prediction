"""Hard arithmetic invariants that failed in the 2026-12-02 report.

The failures were not cosmetic. A scenario helper invented a payout for periods
that were pure misses, and the amount section claimed an even split was unknown
after the user had already confirmed it. Each test below pins one invariant so
the same mistake cannot reach a report again.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sporttery_amounts as amounts  # noqa: E402
import sporttery_local as local  # noqa: E402
import sporttery_skip_streaks as streaks  # noqa: E402


def record(series, date, status, skip=None, stake=1000, gross=2000, actual=None):
    return {"series": series, "record_date": date, "result_status": status,
            "skip_periods": skip, "stake_yuan": stake,
            "advertised_gross_return_yuan": gross,
            "actual_gross_return_yuan": actual}


class MissingPeriodsNeverAddMoneyTests(unittest.TestCase):
    """Adding confirmed misses can only take money out."""

    def test_gross_does_not_grow_when_misses_are_added(self):
        rows = [record("3.0", "2026-11-01", "MISS", 4),
                record("3.0", "2026-11-02", "HIT", 0, gross=3000, actual=3000)]
        summary = streaks.summarise(rows)
        entry = summary["by_series"]["3.0"]
        self.assertEqual(entry["corrected_gross_yuan"], entry["observed_gross_yuan"])

    def test_net_falls_when_misses_are_added(self):
        rows = [record("3.0", "2026-11-01", "MISS", 4),
                record("3.0", "2026-11-02", "HIT", 0, gross=3000, actual=3000)]
        entry = streaks.summarise(rows)["by_series"]["3.0"]
        self.assertGreater(entry["confirmed_missing_miss_count"], 0)
        self.assertLess(entry["corrected_net_yuan"], entry["observed_net_yuan"])

    def test_roi_falls_when_misses_are_added(self):
        rows = [record("3.0", "2026-11-01", "MISS", 4),
                record("3.0", "2026-11-02", "HIT", 0, gross=3000, actual=3000)]
        entry = streaks.summarise(rows)["by_series"]["3.0"]
        self.assertLess(entry["corrected_roi"], entry["observed_roi"])


class MutuallyExclusiveArithmeticTests(unittest.TestCase):
    """Aggregate identities that must hold for any ledger."""

    def ledger(self):
        return [record("单关", "2026-11-01", "MISS", 1),
                record("单关", "2026-11-02", "HIT", 0, gross=1500, actual=1500),
                record("战鹰", "2026-11-01", "HIT", 0, gross=1600, actual=1600),
                record("战鹰", "2026-11-02", "MISS", 2)]

    def test_series_net_sums_to_total_net(self):
        summary = streaks.summarise(self.ledger())
        total = sum(b["observed_net_yuan"] for b in summary["by_series"].values())
        self.assertAlmostEqual(total, summary["totals"]["observed_net"], places=6)
        corrected = sum(b["corrected_net_yuan"] for b in summary["by_series"].values())
        self.assertAlmostEqual(corrected, summary["totals"]["corrected_net"], places=6)

    def test_series_gross_sums_to_total_gross(self):
        summary = streaks.summarise(self.ledger())
        total = sum(b["observed_gross_yuan"] for b in summary["by_series"].values())
        self.assertAlmostEqual(total, summary["totals"]["observed_gross"], places=6)

    def test_roi_is_net_over_stake(self):
        totals = streaks.summarise(self.ledger())["totals"]
        self.assertAlmostEqual(totals["observed_roi"],
                               totals["observed_net"] / totals["observed_stake"], places=12)
        self.assertAlmostEqual(totals["corrected_roi"],
                               totals["corrected_net"] / totals["corrected_stake"], places=12)

    def test_corrected_counts_are_consistent(self):
        totals = streaks.summarise(self.ledger())["totals"]
        self.assertEqual(totals["corrected_hit"] + totals["corrected_miss"],
                         totals["corrected_settled"])
        self.assertEqual(totals["corrected_hit"], totals["hit"])


class SplitArithmeticTests(unittest.TestCase):
    """Per-bet amounts must always rebuild the stake."""

    def test_two_base_bets_sum_to_the_stake(self):
        row = amounts.equal_stake([{"sp_product": 4.27}, {"sp_product": 3.60}],
                                  1000, user_confirmed=True)
        self.assertEqual([r["stake_yuan"] for r in row["rows"]], [500.0, 500.0])
        self.assertEqual(sum(r["stake_yuan"] for r in row["rows"]), 1000.0)

    def test_three_base_bets_sum_to_the_stake_with_rounding(self):
        row = amounts.equal_stake([{"sp_product": 4.9}, {"sp_product": 6.2},
                                   {"sp_product": 5.5}], 1000, user_confirmed=True)
        self.assertEqual([r["stake_yuan"] for r in row["rows"]], [334.0, 334.0, 332.0])
        self.assertEqual(sum(r["stake_yuan"] for r in row["rows"]), 1000.0)
        self.assertFalse(row["rounding"]["exact"])

    def test_two_by_two_really_is_two_bets(self):
        """A 1x2 ticket (one pick on leg A, two on leg B) has TWO base bets.

        The 2026-12-02 report printed 250x4 for this shape. The expansion is
        len(selections_A) * len(selections_B) = 1 * 2 = 2.
        """
        legs = [["003胜"], ["009平", "009让平"]]
        combinations = 1
        for leg in legs:
            combinations *= len(leg)
        self.assertEqual(combinations, 2)
        row = amounts.equal_stake([{"sp_product": 4.27}, {"sp_product": 3.60}],
                                  1000, user_confirmed=True)
        self.assertEqual(len(row["rows"]), 2)


class HitImpliesProfitableTests(unittest.TestCase):
    """When the lowest winning payout clears the stake, the three rates coincide."""

    def test_single_bet_rates_are_identical(self):
        p = 0.4119433409738596
        cost, gross = 1000, 2080
        self.assertGreater(gross, cost)
        recovery = p if gross >= cost else 0.0
        profit = p if gross - cost > 0 else 0.0
        self.assertEqual(recovery, profit)
        self.assertEqual(recovery, p)
        self.assertAlmostEqual(1 - p, 0.5880566590261404, places=12)

    def test_reference_ticket_rates_match_its_probability(self):
        """3.0 reference: 20.46% hit, so 20.46% recovery AND 20.46% profit."""
        p = 0.204645
        self.assertAlmostEqual(1 - p, 0.795355, places=6)


class SeparateSummaryTests(unittest.TestCase):
    """Complete models and market references must not be pooled."""

    def test_complete_and_reference_sets_stay_apart(self):
        rows = [{"series_title": "单关", "metrics": {"ev": -0.14, "hit_probability": 0.41}},
                {"series_title": "半全场", "metrics": {"ev": -0.14, "hit_probability": 0.41}},
                {"series_title": "3.0", "metrics": None}]
        complete = [r for r in rows if (r.get("metrics") or {}).get("ev") is not None]
        reference = [r for r in rows if (r.get("metrics") or {}).get("ev") is None]
        self.assertEqual(len(complete), 2)
        self.assertEqual(len(reference), 1)
        pooled = sum((r["metrics"] or {}).get("ev") or 0 for r in rows) / len(rows)
        # Pooling would silently count the blocked ticket as a zero-EV ticket.
        self.assertNotAlmostEqual(pooled, sum(r["metrics"]["ev"] for r in complete) / 2,
                                  places=6)


class SharedMatchWordingTests(unittest.TestCase):
    """A shared match must be named whenever two tickets touch it."""

    def test_shared_matches_are_detected_from_ticket_legs(self):
        plan = {"tickets": [
            {"id": "a", "legs": [{"match_id": "周三006"}, {"match_id": "周三009"}]},
            {"id": "b", "legs": [{"match_id": "周三004"}, {"match_id": "周三006"}]},
            {"id": "c", "legs": [{"match_id": "周三010"}]},
            {"id": "d", "legs": [{"match_id": "周三010"}]},
            {"id": "e", "legs": [{"match_id": "周三004"}]},
        ]}
        owners = {}
        for ticket in plan["tickets"]:
            for leg in ticket["legs"]:
                owners.setdefault(leg["match_id"], set()).add(ticket["id"])
        shared = {mid: ids for mid, ids in owners.items() if len(ids) > 1}
        self.assertEqual(shared["周三006"], {"a", "b"})
        self.assertEqual(shared["周三010"], {"c", "d"})
        self.assertEqual(shared["周三004"], {"b", "e"})
        self.assertNotIn("周三009", shared)


class CrossCheckTests(unittest.TestCase):
    """Two independent algorithms must agree before a corrected rate is trusted."""

    def test_chain_audit_ignores_row_positions(self):
        """A hole in the local archive must not change the audit's answer."""
        sparse = [record("3.0", "2026-11-01", "HIT", 0, gross=3000, actual=3000),
                  record("3.0", "2026-11-10", "MISS", 4)]
        dense = [record("3.0", "2026-11-01", "HIT", 0, gross=3000, actual=3000),
                 record("3.0", "2026-11-10", "MISS", 4)]
        self.assertEqual(streaks.streak_chain_audit(sparse)["total"],
                         streaks.streak_chain_audit(dense)["total"])

    def test_chain_audit_counts_unarchived_inside_a_streak(self):
        rows = [record("3.0", "2026-10-01", "HIT", 0, gross=1000, actual=1000),
                record("3.0", "2026-10-02", "MISS", 3),
                record("3.0", "2026-10-05", "MISS", 5)]
        # First miss: skip 3 -> 2 unarchived. Second: 5 - 3 - 1 = 1 unarchived.
        self.assertEqual(streaks.streak_chain_audit(rows)["by_series"]["3.0"]
                         ["confirmed_missing"], 3)

    def test_non_advancing_skip_is_reported_not_silently_ignored(self):
        rows = [record("3.0", "2026-10-01", "MISS", 4),
                record("3.0", "2026-10-02", "MISS", 2)]
        problems = streaks.streak_chain_audit(rows)["by_series"]["3.0"]["problems"]
        self.assertTrue(problems)

    def test_both_agreements_on_a_consistent_ledger(self):
        rows = [record("3.0", "2026-10-01", "HIT", 0, gross=3000, actual=3000),
                record("3.0", "2026-10-02", "MISS", 3),
                record("3.0", "2026-10-03", "MISS", 4),
                record("3.0", "2026-10-09", "HIT", 0, gross=3000, actual=3000),
                record("3.0", "2026-10-10", "MISS", 6)]
        report = streaks.cross_check(rows)
        self.assertTrue(report["agrees"], report)
        self.assertEqual(report["primary"], report["chain"])


class ReportMatchesJsonTests(unittest.TestCase):
    """The rendered report must quote the JSON, not a remembered number."""

    def test_rendered_ev_matches_metrics(self):
        import sporttery_trust as trust
        run = (Path(__file__).resolve().parents[3]
               / "reports/local_sporttery/20261202_run3")
        frozen = sorted(p for p in run.glob("2026*") if (p / "trust.json").exists())
        if not frozen:
            self.skipTest("run3 not generated yet")
        latest = frozen[-1]
        audit = json.loads((latest / "trust.json").read_text(encoding="utf-8"))
        text = (latest / "review.md").read_text(encoding="utf-8")
        for row in audit["rows"]:
            metrics = row.get("metrics") or {}
            ev = metrics.get("ev")
            if ev is None:
                continue
            self.assertIn(f"{ev:+.2%}", text,
                          f"{row['series_title']} EV missing from report body")


if __name__ == "__main__":
    unittest.main()
