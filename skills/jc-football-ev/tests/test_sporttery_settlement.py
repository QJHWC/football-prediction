"""Offline settlement oracles, source reconciliation and immutable replay."""

import copy
import hashlib
import itertools
import math
import socket
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_local as local
import sporttery_mentor as mentor
import sporttery_settlement as settlement
sys.path.pop(0)
import test_sporttery_mentor as fixtures

FROZEN = local.ROOT / "reports/local_sporttery/20260907_212101_099803_mentor"
NOW = datetime(2026, 9, 8, 8, tzinfo=timezone.utc)


def bundle():
    return [local.load_json(FROZEN / f"{name}.json") for name in ("review", "mentor", "annotations", "evidence")]


def result_document():
    return local.load_json(SCRIPTS.parent / "data/local_sporttery/results_20260907.json")


def checked_result(score, half=None):
    return dict(ready=True, score_90=score, half_time=half,
                sources=[dict(title="Synthetic final", url="https://results.invalid/final")])


class SettlementTests(unittest.TestCase):
    def settle(self, rows, components, results):
        return settlement.settle_ticket(fixtures.ticket(rows, components), results)

    def test_mutually_exclusive_total_goals_have_only_one_payout(self):
        rows = [fixtures.row("ZJQ", "2", .3, 3), fixtures.row("ZJQ", "3", .2, 4)]
        value = self.settle(rows, [[0], [1]], {"A": checked_result([1, 1])})
        self.assertTrue(value["hit"])
        self.assertEqual([r["won"] for r in value["components"]], [True, False])
        self.assertEqual(value["equal_stake_scenario"]["gross_multiple"], 1.5)
        self.assertEqual(value["equal_stake_scenario"]["net_multiple"], .5)
        self.assertAlmostEqual(value["equal_return_scenario"]["gross_multiple"], 12 / 7)
        self.assertIsNone(value["actual_net_yuan"])

    def test_hit_does_not_always_mean_profit(self):
        rows = [fixtures.row("SPF", "主胜", .6, 1.4), fixtures.row("SPF", "平", .2, 4)]
        value = self.settle(rows, [[0], [1]], {"A": checked_result([1, 0])})
        self.assertTrue(value["hit"])
        self.assertFalse(value["equal_stake_scenario"]["profit"])
        self.assertAlmostEqual(value["equal_stake_scenario"]["net_multiple"], -.3)

    def test_integer_handicap_is_not_asian_push(self):
        for selection, won in (("让胜", False), ("让平", True), ("让负", False)):
            rows = [fixtures.row("RQSPF", selection, .4, 3, line=1)]
            value = self.settle(rows, [[0]], {"A": checked_result([1, 2])})
            self.assertEqual(value["hit"], won)
            self.assertEqual(value["equal_stake_scenario"]["gross_multiple"], 3 if won else 0)

    def test_score_other_and_seven_plus(self):
        for play, selection, score in (("BF", "胜其它", [6, 0]), ("BF", "平其它", [4, 4]),
                                      ("BF", "负其它", [1, 6]), ("ZJQ", "7+", [4, 3])):
            self.assertTrue(self.settle([fixtures.row(play, selection, .1)], [[0]], {"A": checked_result(score)})["hit"])

    def test_half_full_requires_half_time(self):
        rows = [fixtures.row("BQC", "胜平", .1, 10)]
        self.assertEqual(self.settle(rows, [[0]], {"A": checked_result([1, 1])})["status"], "pending")
        self.assertTrue(self.settle(rows, [[0]], {"A": checked_result([1, 1], [1, 0])})["hit"])
        self.assertFalse(self.settle(rows, [[0]], {"A": checked_result([1, 1], [0, 1])})["hit"])

    def test_system_components_can_win_together(self):
        rows = [fixtures.row("SPF", "主胜", .5, sp, mid=str(i)) for i, sp in enumerate((2, 3, 4))]
        components = [list(c) for n in (2, 3) for c in itertools.combinations(range(3), n)]
        result = self.settle(rows, components, {str(i): checked_result([1, 0]) for i in range(3)})
        self.assertEqual(result["equal_stake_scenario"]["gross_multiple"], (6 + 8 + 12 + 24) / 4)
        self.assertIsNone(result["equal_return_scenario"])

    def test_component_corruption_and_unknown_choices_rejected(self):
        ticket = fixtures.ticket([fixtures.row("SPF", "主胜", .5, 2)], [[0]])
        for mutation in (lambda t: t["components"][0].update(sp_product=9),
                         lambda t: t.update(base_bets=2),
                         lambda t: t.update(multiplier=2, cost_yuan=2),
                         lambda t: t["components"].append(copy.deepcopy(t["components"][0])),
                         lambda t: t["selections"][0].update(outcome="unsupported")):
            changed = copy.deepcopy(ticket)
            mutation(changed)
            with self.assertRaises(ValueError):
                settlement.settle_ticket(changed, {"A": checked_result([1, 0])})


class SourcedReplayTests(unittest.TestCase):
    def build(self, data=None, results=None):
        return settlement.build_settlement(*(data or bundle()), results or result_document(), NOW)

    def test_yesterday_results_do_not_rewrite_forecasts_or_picks(self):
        data = bundle()
        before = copy.deepcopy(data)
        report = self.build(data)
        rows = {r["series_title"]: r for r in report["rows"]}
        self.assertTrue(rows["单关"]["hit"])
        for title in ("战鹰", "3.0", "高进球"):
            self.assertFalse(rows[title]["hit"])
        self.assertEqual(rows["2.0"]["status"], "conditional")
        self.assertEqual(report["summary"]["all_original_plans"]["samples"], 4)
        self.assertEqual(report["summary"]["all_original_plans"]["hits"], 1)
        self.assertEqual(report["summary"]["frozen_relative_picks"]["samples"], 2)
        self.assertEqual(report["summary"]["frozen_relative_picks"]["hits"], 0)
        self.assertEqual([r["series_title"] for r in report["rows"] if r["was_relative_pick"]], ["战鹰", "高进球"])
        for r, old in zip(report["rows"], data[1]["rows"]):
            self.assertEqual(r["frozen_probability"], old["metrics"]["hit_probability"])
            self.assertIsNone(r["actual_net_yuan"])
        self.assertEqual(data, before)
        self.assertNotRegex(settlement.render(report), r"图\d")

    def test_nonfinal_cached_score_and_extra_time_do_not_settle(self):
        for state, scope in (("in_progress", "regulation_90"), ("finished", "includes_extra_time")):
            results = result_document()
            match = next(m for m in results["matches"] if m["match_id"] == "周一008")
            match.update(score_90=[2, 2], status=state, settlement_scope=scope)
            report = self.build(results=results)
            self.assertEqual(report["rows"][0]["status"], "pending")
            self.assertEqual(report["summary"]["all_original_plans"]["samples"], 3)

    def test_conflicting_final_and_half_time_sources_rejected(self):
        for field in ("score_90", "half_time"):
            results = result_document()
            match = results["matches"][0]
            if field == "half_time":
                match["half_time"] = [1, 0]
            match["sources"][0][field] = [0, 1]
            with self.assertRaisesRegex(ValueError, "conflicting"):
                self.build(results=results)

    def test_conflicting_duplicate_matches_rejected(self):
        results = result_document()
        other = copy.deepcopy(results["matches"][0])
        other.update(score_90=[0, 0])
        other["sources"][0]["score_90"] = [0, 0]
        results["matches"].append(other)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.build(results=results)

    def test_invalid_score_identity_time_and_source_rejected(self):
        cases = (lambda m: m.update(score_90=[-1, 0]), lambda m: m.update(score_90=[True, 0]),
                 lambda m: m.update(home="Wrong team"), lambda m: m.update(observed_at="2026-09-09T00:00:00Z"),
                 lambda m: m.update(sources=[]), lambda m: m.update(half_time=[2, 0]))
        for change in cases:
            results = result_document()
            change(results["matches"][0])
            with self.assertRaises(ValueError):
                self.build(results=results)

    def test_frozen_hash_mismatches_rejected(self):
        for index in (0, 2, 3):
            data = bundle()
            data[index]["changed_after_freeze"] = True
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                self.build(data)

    def test_probability_scoring_is_binary_and_missing_is_not_zero(self):
        report = self.build()
        p = report["rows"][0]["frozen_probability"]
        scores = report["rows"][0]["forecast_scores"]
        self.assertAlmostEqual(scores["frozen_consensus"]["brier"], (p - 1) ** 2)
        self.assertAlmostEqual(scores["frozen_consensus"]["log_loss"], -math.log(p))
        self.assertNotIn("independent_model_unvalidated", scores)
        paired = report["summary"]["all_original_plans"]["paired_model_vs_market"]
        self.assertEqual(paired["samples"], 1)

    def test_repeated_reports_deduplicate_and_conflicts_reject(self):
        report = self.build()
        empty = dict(schema_version="sporttery-settlement-ledger/v1", rows=[])
        once = settlement.merge_ledger(empty, report)
        self.assertEqual(settlement.merge_ledger(once, report), once)
        changed = copy.deepcopy(report)
        changed["rows"][0]["frozen_probability"] = .9
        with self.assertRaisesRegex(ValueError, "conflicting"):
            settlement.merge_ledger(once, changed)

    def test_semantic_reordering_does_not_duplicate_or_conflict(self):
        report = self.build()
        changed = copy.deepcopy(report)
        for row in changed["rows"]:
            row["components"].reverse()
            for name in ("equal_stake_scenario", "equal_return_scenario"):
                if row.get(name):
                    row[name]["allocation_fractions"].reverse()
        empty = dict(schema_version="sporttery-settlement-ledger/v1", rows=[])
        first = settlement.merge_ledger(empty, report)
        self.assertEqual(settlement.merge_ledger(first, changed), first)

    def test_old_key_encoding_is_normalized_without_double_counting(self):
        report = self.build()
        empty = dict(schema_version="sporttery-settlement-ledger/v1", rows=[])
        first = settlement.merge_ledger(empty, report)
        legacy = copy.deepcopy(first)
        for row in legacy["rows"]:
            row["sample_key"] = "old-encoding-" + row["sample_key"]
            for choice in row["resolved_selections"]:
                choice["handicap"] = int(choice["handicap"])
        legacy["rows"] += copy.deepcopy(first["rows"])
        merged = settlement.merge_ledger(legacy, report)
        self.assertEqual(len(merged["rows"]), 5)
        self.assertEqual(merged["summary"]["all_original_plans"]["samples"], 4)
        self.assertEqual(merged["summary"], first["summary"])

    def test_numerical_summation_roundoff_is_not_new_forecast(self):
        report = self.build()
        empty = dict(schema_version="sporttery-settlement-ledger/v1", rows=[])
        first = settlement.merge_ledger(empty, report)
        changed = copy.deepcopy(report)
        changed["rows"][0]["frozen_probability"] += 5e-16
        self.assertEqual(settlement.merge_ledger(first, changed), first)
        changed["rows"][0]["frozen_probability"] += 1e-6
        with self.assertRaisesRegex(ValueError, "conflicting"):
            settlement.merge_ledger(first, changed)

    def test_large_odds_products_use_relative_tolerance(self):
        values = (100.01, 100.03, 100.07)
        a, b = math.prod(values), math.prod((values[1], values[2], values[0]))
        self.assertNotEqual(a, b)
        self.assertTrue(settlement.same_signature({"sp": a}, {"sp": b}))
        self.assertFalse(settlement.same_signature({"sp": a}, {"sp": a + .01}))
        report = self.build()
        report["rows"][0]["components"][0]["frozen_sp_product"] = a
        empty = dict(schema_version="sporttery-settlement-ledger/v1", rows=[])
        first = settlement.merge_ledger(empty, report)
        report["rows"][0]["components"][0]["frozen_sp_product"] = b
        self.assertEqual(settlement.merge_ledger(first, report), first)

    def test_cli_is_offline_idempotent_and_leaves_frozen_files_untouched(self):
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FROZEN.iterdir() if p.is_file()}
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            args = ["--run-dir", str(FROZEN), "--results", str(SCRIPTS.parent / "data/local_sporttery/results_20260907.json"),
                    "--out-dir", str(path / "reports"), "--ledger", str(path / "ledger.json")]
            with mock.patch.object(socket, "socket", side_effect=AssertionError("network forbidden")):
                self.assertEqual(settlement.main(args), 0)
                ledger_before = (path / "ledger.json").read_bytes()
                self.assertEqual(settlement.main(args), 0)
            self.assertEqual((path / "ledger.json").read_bytes(), ledger_before)
            self.assertEqual(len(list((path / "reports").iterdir())), 2)
        after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FROZEN.iterdir() if p.is_file()}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
