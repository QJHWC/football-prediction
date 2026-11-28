"""Name identity, final buy gates, and frozen prediction invariants."""

import copy
import itertools
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_local as local
import sporttery_mentor as mentor
from sporttery_names import SERIES_TITLES, series_identity
sys.path.pop(0)
import test_sporttery_local as fixtures
import test_sporttery_mentor as old

FROZEN = local.ROOT / "reports/local_sporttery/20260907_212101_099803_mentor"


class NameAndGateTests(unittest.TestCase):
    def positive(self):
        *_, evidence, plan, review, notes = old.IntegrationTests().setup_report()
        notes["tickets"][0]["series_title"] = "Synthetic poster"
        return evidence, review, notes

    def build(self, evidence, review, notes):
        return mentor.build_mentor(review, old.ledger(), notes, evidence, fixtures.NOW)

    def test_positive_original_is_purchase_candidate(self):
        report = self.build(*self.positive())
        self.assertTrue(report["rows"][0]["buy_qualified"])
        self.assertEqual(len(report["purchase_recommendations"]), 1)

    def test_late_source_failure_clears_purchase_qualification(self):
        data = self.positive()
        with mock.patch.object(mentor, "source_scenarios", return_value=([], ["source unavailable"])):
            report = self.build(*data)
        self.assertTrue(report["rows"][0]["unavailable"])
        self.assertFalse(report["rows"][0]["buy_qualified"])
        self.assertEqual(report["purchase_recommendations"], [])

    def test_calculation_exception_clears_purchase_qualification(self):
        data = self.positive()
        with mock.patch.object(mentor, "payout_distribution", side_effect=ValueError("oracle failure")):
            report = self.build(*data)
        self.assertFalse(report["rows"][0]["buy_qualified"])
        self.assertEqual(report["purchase_recommendations"], [])

    def test_nonfinite_or_nonpositive_final_ev_never_passes(self):
        evidence, review, notes = self.positive()
        for value in (None, 0, -.1, True):
            with self.subTest(value=value):
                changed = copy.deepcopy(review)
                changed["tickets"][0]["stress_ev"] = value
                self.assertEqual(self.build(evidence, changed, notes)["purchase_recommendations"], [])
        for value in (float("nan"), float("inf")):
            changed = copy.deepcopy(review)
            changed["tickets"][0]["stress_ev"] = value
            with self.assertRaises(ValueError):
                self.build(evidence, changed, notes)
        row = self.build(evidence, review, notes)["rows"][0]
        for value in (None, 0, -.1, float("nan"), float("inf"), True):
            row["metrics"]["ev"] = value
            self.assertEqual(mentor.purchase_recommendations([row]), [])

    def test_missing_or_conflicting_names_block_only_purchase(self):
        evidence, review, notes = self.positive()
        for series, title in (("a", None), ("single", "高进球"), ("combo_2", 2.0), ("a", "图2")):
            changed = copy.deepcopy(notes)
            changed["tickets"][0].update(series_id=series, series_title=title)
            report = self.build(evidence, review, changed)
            self.assertFalse(report["rows"][0]["identity_confirmed"])
            self.assertEqual(report["purchase_recommendations"], [])
            self.assertIsNotNone(report["rows"][0]["metrics"])

    def test_known_old_series_migrate_without_image_position(self):
        for series, title in SERIES_TITLES.items():
            self.assertEqual(series_identity(dict(series_id=series, label="图99：原票"))["label"], title + "：原票")

    def test_unconfirmed_allocation_semantics_and_stale_are_not_buys(self):
        evidence, review, notes = self.positive()
        for flag in ("allocation_confirmed", "semantics_confirmed"):
            changed = copy.deepcopy(notes)
            changed["tickets"][0][flag] = False
            self.assertEqual(self.build(evidence, review, changed)["purchase_recommendations"], [])
        stale = mentor.build_mentor(review, old.ledger(), notes, evidence, fixtures.NOW + timedelta(hours=1))
        self.assertEqual(stale["purchase_recommendations"], [])

    def test_purchase_limit_and_relative_ranking_do_not_leak(self):
        row = self.build(*self.positive())["rows"][0]
        rows = [dict(copy.deepcopy(row), ticket_id=str(i), series_id=str(i), label=str(i)) for i in range(4)]
        # Equal stress EV for all four; row 0 gets the best hit estimate but a
        # negative central EV. Hit probability is no longer a primary sort key,
        # so a high floor_hit must not buy the top slot any more.
        rows[0]["source_floor_hit"] = .99
        rows[0]["metrics"]["ev"] = -.2
        picks = mentor.purchase_recommendations(rows)
        self.assertEqual(len(picks), 2)
        self.assertNotIn("0", [p["ticket_id"] for p in picks])
        self.assertNotEqual(mentor.relative_shortlist(rows)[0]["ticket_id"], "0")
        # ...and the relative list itself still confers no purchase permission.
        self.assertNotIn("0", [p["ticket_id"] for p in mentor.relative_shortlist(rows)])

    def test_stale_same_lineage_does_not_shadow_accepted_reference(self):
        raw, snapshot, evidence, plan, _, notes = old.IntegrationTests().setup_report()
        reference = evidence["matches"][0]["references"][0]
        expired = dict(reference, observed_at="2026-01-01T00:00:00+00:00")
        evidence["matches"][0]["references"].insert(0, expired)
        review = local.build_review(plan, snapshot, evidence, fixtures.NOW)
        report = self.build(evidence, review, notes)
        self.assertFalse(report["rows"][0]["unavailable"])
        self.assertEqual(len(report["rows"][0]["source_scenarios"]), 1)
        self.assertEqual(report["rows"][0]["source_scenarios"][0]["source_receipts"][0]["observed_at"], reference["observed_at"])

    def test_optional_independent_model_errors_do_not_remove_main_result(self):
        evidence, review, notes = self.positive()
        evidence["matches"][0]["independent_model_check"] = dict(
            selection=dict(play="SPF", outcome="主胜"), settlement_scope="regulation_90",
            uses_sporttery=False, observed_at=fixtures.NOW.isoformat(),
            published_selected_win_probability=.9)
        for key, value in (("source_url", None), ("published_selected_win_probability", None),
                           ("published_selected_win_probability", float("nan"))):
            changed = copy.deepcopy(evidence)
            changed["matches"][0]["independent_model_check"]["source_url"] = "https://model.invalid/check"
            changed["matches"][0]["independent_model_check"][key] = value
            report = self.build(changed, review, notes)
            self.assertIsNone(report["rows"][0]["independent_model_sensitivity"])
            self.assertTrue(report["rows"][0]["buy_qualified"])
            self.assertIn("independent_model_warning", report["rows"][0])

    def test_all_120_upload_orders_preserve_frozen_numbers_history_and_rank(self):
        data = {name: local.load_json(FROZEN / f"{name}.json") for name in
                ("review", "mentor", "history", "annotations", "evidence")}
        named = local.load_json(SCRIPTS.parent / "data/local_sporttery/shop_annotations_20260907.json")
        expected = {r["ticket_id"]: r for r in data["mentor"]["rows"]}
        source = lambda ticket, *_: (expected[ticket["id"]]["source_scenarios"], [])
        now = local.timestamp(data["review"]["generated_at"])
        for order in itertools.permutations(range(5)):
            review, notes = copy.deepcopy(data["review"]), copy.deepcopy(named)
            review["tickets"] = [review["tickets"][i] for i in order]
            notes["tickets"] = [notes["tickets"][i] for i in reversed(order)]
            with mock.patch.object(mentor, "source_scenarios", side_effect=source):
                result = mentor.build_mentor(review, data["history"], notes, data["evidence"], now)
            self.assertEqual(result["purchase_recommendations"], [])
            # Stage order is 资格 → 压力EV → 中心EV → 数据质量 → 共同风险. On this
            # frozen day 高进球 has the better stress EV (-0.3837 vs -0.4018), so the
            # pair swapped from the retired hit-first order; the pair itself is stable.
            self.assertEqual([p["series_title"] for p in result["relative_shortlist"]], ["高进球", "战鹰"])
            # Six canonical series exist but this frozen day carried five posters,
            # so compare the rows against their canonical order, not the full list.
            order = list(SERIES_TITLES.values())
            titles = [r["series_title"] for r in result["rows"]]
            self.assertEqual(titles, [t for t in order if t in titles])
            self.assertEqual(len(titles), 5)
            for row in result["rows"]:
                self.assertEqual(row["metrics"], expected[row["ticket_id"]]["metrics"])
                self.assertEqual(row["history"], expected[row["ticket_id"]]["history"])
            self.assertTrue(mentor.render(result).startswith("今天没有通过检查的购买方案"))
            self.assertNotRegex(mentor.render(result), r"图\d")
            labels = {row["ticket_id"]: row["label"] for row in result["rows"]}
            self.assertNotRegex(local.render_report(review, labels), r"图\d")

    def test_full_frozen_pipeline_replay_without_source_mocks(self):
        data = {name: local.load_json(FROZEN / f"{name}.json") for name in
                ("review", "mentor", "shop_plan", "snapshot", "history", "annotations", "evidence")}
        now = local.timestamp(data["review"]["generated_at"])
        rebuilt = local.build_review(data["shop_plan"], data["snapshot"], data["evidence"], now)
        named = local.load_json(SCRIPTS.parent / "data/local_sporttery/shop_annotations_20260907.json")
        result = mentor.build_mentor(rebuilt, data["history"], named, data["evidence"], now)
        self.assertEqual(result["purchase_recommendations"], [])
        for row, frozen in zip(result["rows"], data["mentor"]["rows"]):
            self.assertEqual(row["metrics"], frozen["metrics"])
            self.assertEqual(row["stress_ev"], frozen["stress_ev"])

    def test_historical_name_display_preserves_old_selection_not_buy_permission(self):
        frozen = local.load_json(FROZEN / "mentor.json")
        notes = local.load_json(FROZEN / "annotations.json")
        original = copy.deepcopy(frozen)
        named = mentor.frozen_display_report(frozen, notes)
        self.assertEqual(frozen, original)
        self.assertEqual(named["purchase_recommendations"], [])
        self.assertEqual(named["relative_shortlist"], [])
        self.assertEqual([p["series_title"] for p in named["historical_relative_shortlist"]], ["战鹰", "高进球"])
        self.assertNotRegex(mentor.render(named), r"图\d")
        self.assertTrue(mentor.render(named).startswith("历史展示"))
        for row, before in zip(named["rows"], frozen["rows"]):
            self.assertEqual(row["metrics"], before["metrics"])
            self.assertEqual(row["source_scenarios"], before["source_scenarios"])


if __name__ == "__main__":
    unittest.main()
