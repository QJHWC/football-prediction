"""Regression tests for the offline, replay-only Sporttery harness.

They read the real frozen 2026-11-26 artifacts and never write into them.  A
missing artifact means the replay is unavailable, so the affected test skips
rather than inventing a fixture.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import sporttery_regression as regression  # noqa: E402

DATA = ROOT / "data/local_sporttery"
PLAN = DATA / "2026-11-26_shop_plan.json"
ANNOTATIONS = DATA / "2026-11-26_annotations.json"
EVIDENCE = DATA / "2026-11-26_evidence.json"
SNAPSHOT = DATA / "2026-11-26_snapshot.json"
REPORTS = ROOT / "reports/local_sporttery"
REVIEW = REPORTS / regression.REVIEW_RUN / "review.json"
MENTOR = REPORTS / regression.MENTOR_RUN / "mentor.json"
TRUST = REPORTS / regression.REVIEW_RUN / "trust.json"
SCRIPT = SCRIPTS / "sporttery_regression.py"

INPUTS = (PLAN, ANNOTATIONS, EVIDENCE, SNAPSHOT, REVIEW, MENTOR, TRUST)
EXPECTED_CHECK_IDS = [
    "match_mapping", "unit_expansion", "joint_event_structure",
    "probability_normalisation", "ev_formula", "price_timing", "gating",
    "bqc_reference_separation", "correlation_exposure", "no_mutation",
]


def require_artifacts(testcase):
    missing = [str(path) for path in INPUTS if not path.is_file()]
    if missing:
        testcase.skipTest("frozen artifacts unavailable: %s" % ", ".join(missing))


def baseline_document():
    """One harness run over the untouched frozen artifacts."""
    return regression.run(str(PLAN), str(ANNOTATIONS), str(EVIDENCE), str(SNAPSHOT),
                          str(REPORTS), out=None)


def check_of(document, check_id):
    for check in document["checks"]:
        if check["id"] == check_id:
            return check
    raise AssertionError("check %s missing" % check_id)


def mutate_sp(plan, ticket_id, selection_index, sp):
    """In-memory only: inject an explicit, deliberately wrong SP on one selection."""
    plan_mutated = copy.deepcopy(plan)
    cursor = 0
    for ticket in plan_mutated["tickets"]:
        if ticket["id"] != ticket_id:
            continue
        for leg in ticket["legs"]:
            for selection in leg["selections"]:
                if cursor == selection_index:
                    selection["sp"] = sp
                cursor += 1
    return plan_mutated


class FrozenReplayTests(unittest.TestCase):
    def test_every_check_id_is_reported_with_a_status(self):
        require_artifacts(self)
        document = baseline_document()
        self.assertEqual([check["id"] for check in document["checks"]],
                         EXPECTED_CHECK_IDS)
        self.assertEqual(sorted(document["check_ids"]), sorted(EXPECTED_CHECK_IDS))
        for check in document["checks"]:
            self.assertIn(check["status"], ("pass", "fail", "blocked"))
            self.assertIsInstance(check["detail"], str)
            self.assertIsInstance(check["evidence"], dict)
        self.assertEqual(document["status"], "pass")
        self.assertEqual(document["blocked"], [])
        self.assertEqual(document["failed"], [])

    def test_unit_expansion_reproduces_2200_cents(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "unit_expansion")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["total"]["units"], 11)
        self.assertEqual(evidence["total"]["cost_cents"], 2200)
        for ticket_id, (units, cents) in regression.EXPECTED_UNITS.items():
            record = evidence["tickets"][ticket_id]
            self.assertEqual((record["units"], record["cost_cents"]), (units, cents))
        self.assertEqual(evidence["mentor_discrepancies"], [])
        mentor = json.loads(MENTOR.read_text(encoding="utf-8"))
        self.assertAlmostEqual(evidence["mentor_unit_cost_total_yuan"],
                               sum(row["unit_cost_yuan"] for row in mentor["rows"]), 12)

    def test_match_mapping_and_used_matches(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "match_mapping")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["used_matches"], sorted(regression.EXPECTED_MATCHES))
        self.assertEqual(evidence["duplicate_fixture_ids"], [])
        self.assertTrue(evidence["snapshot_raw_digest_ok"])
        for leg in evidence["legs"]:
            self.assertTrue(leg["resolved"])
            self.assertEqual(leg["snapshot_home"], leg["plan_home"])
            self.assertEqual(leg["snapshot_away"], leg["plan_away"])
            self.assertIsNotNone(leg["kickoff"])

    def test_joint_event_structure_keeps_the_double_draw_split(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "joint_event_structure")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        for ticket_id, components in regression.EXPECTED_COMPONENTS.items():
            self.assertEqual(evidence[ticket_id]["components"], components)
        two_draw = evidence["dual_draw_leg"]
        self.assertEqual(two_draw["selections"],
                         [{"play": "SPF", "outcome": "平", "handicap": 0},
                          {"play": "RQSPF", "outcome": "让平", "handicap": 1}])
        self.assertFalse(two_draw["same_component"])
        self.assertTrue(two_draw["each_component_holds_at_most_one"])
        joint = evidence["joint_probability"]
        self.assertTrue(joint["strictly_greater"])
        self.assertGreater(joint["two_component_hit_probability"],
                           joint["single_component_product_upper_bound"])
        for ticket_id in regression.EXPECTED_COMPONENTS:
            for match_ids in evidence[ticket_id]["component_match_ids"]:
                self.assertEqual(len(match_ids), len(set(match_ids)))

    def test_probability_normalisation_residuals(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "probability_normalisation")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["problems"], [])
        for match in evidence["per_match"]:
            for group, record in match["groups"].items():
                self.assertLessEqual(abs(record["residual"]), 1e-9, (match["match_id"], group))
            for outcome in match["negative_probabilities"]:
                self.fail("negative probability reported: %r" % (outcome,))
            cluster = match["score_cluster"]
            self.assertGreaterEqual(cluster["sum"], 0.0)
            self.assertLessEqual(cluster["sum"], 1.0 + 1e-9)
            self.assertTrue(cluster["non_negative"])
        for vector in evidence["bqc_nine_cell_vectors"]:
            self.assertEqual(vector["cells"], 9)
            self.assertLessEqual(abs(vector["sum"] - 1.0), 1e-9)

    def test_ev_recomputation_matches_the_four_tickets_with_metrics(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "ev_formula")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        expected = {"combo2_009_005", "combo3_003_011", "gaojinqiu_004", "zhanying_005"}
        self.assertEqual(set(evidence["tickets"]), expected)
        mentor = json.loads(MENTOR.read_text(encoding="utf-8"))
        stored = {row["ticket_id"]: row["metrics"] for row in mentor["rows"]
                  if isinstance(row.get("metrics"), dict)}
        for ticket_id, record in evidence["tickets"].items():
            expected_ev = ((stored[ticket_id]["expected_prize_cents"]
                            + stored[ticket_id]["expected_refund_cents"])
                           / stored[ticket_id]["cost_cents"] - 1)
            self.assertAlmostEqual(record["recomputed_ev"], expected_ev, 12)
            self.assertAlmostEqual(record["stored_ev"], expected_ev, 9)
            self.assertLessEqual(record["abs_delta"], 1e-9)
            self.assertLessEqual(abs(record["zero_return_plus_cash_profit"] - 1.0), 1e-9)
        self.assertEqual(set(evidence["tickets_without_metrics"]),
                         {"htft_003", "single_008"})
        for record in evidence["profit_probability_report"].values():
            self.assertTrue(record["reported_not_required"])

    def test_price_timing_matches_the_frozen_snapshot_for_every_plan_selection(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "price_timing")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        # The plan carries 13 priced selections (12 distinct notes after the
        # double-draw leg expands into two units); both counts are reported.
        self.assertEqual(evidence["leg_count"], 13)
        self.assertEqual(evidence["leg_count_from_plan"], 13)
        expected = {("combo2_009_005", 0): ("周四009", "SPF", "主胜", 1.17),
                    ("combo2_009_005", 1): ("周四005", "SPF", "平", 3.80),
                    ("combo2_009_005", 2): ("周四005", "RQSPF", "让平", 3.05),
                    ("combo3_003_011", 0): ("周四003", "SPF", "客胜", 2.20),
                    ("combo3_003_011", 1): ("周四011", "SPF", "主胜", 1.47),
                    ("htft_003", 0): ("周四003", "BQC", "平平", 4.60),
                    ("htft_003", 1): ("周四003", "BQC", "平负", 4.90),
                    ("htft_003", 2): ("周四003", "BQC", "平胜", 6.35),
                    ("single_008", 0): ("周四008", "BQC", "胜胜", 1.43),
                    ("gaojinqiu_004", 0): ("周四004", "ZJQ", "3", 3.35),
                    ("gaojinqiu_004", 1): ("周四004", "ZJQ", "4", 4.00),
                    ("zhanying_005", 0): ("周四005", "ZJQ", "2", 3.15),
                    ("zhanying_005", 1): ("周四005", "ZJQ", "3", 3.05)}
        self.assertEqual(len(evidence["legs"]), len(expected))
        for leg in evidence["legs"]:
            key = (leg["ticket_id"], leg["selection_index"])
            self.assertIn(key, expected)
            self.assertEqual((leg["match_id"], leg["play"], leg["outcome"]),
                             expected[key][:3])
            self.assertAlmostEqual(leg["plan_sp"], expected[key][3], 9)
            self.assertAlmostEqual(leg["snapshot_sp"], expected[key][3], 9)
            self.assertTrue(leg["sp_equal"])
            self.assertIsNotNone(leg["snapshot_quote_updated_at"])
            if leg["play"] == "RQSPF":
                self.assertTrue(leg["handicap_matches"])
        self.assertEqual(evidence["problems"], [])
        self.assertEqual(evidence["annotation_prose_audit"]["gating"], False)

        # In-memory mutation of one leg: the harness must fail, never normalise.
        plan = regression.load_json(PLAN)
        mutated = mutate_sp(plan, "htft_003", 1, 6.35)  # poster prose, not the official SP
        document = regression.run(str(PLAN), str(ANNOTATIONS), str(EVIDENCE),
                                  str(SNAPSHOT), str(REPORTS), out=None,
                                  plan_transform=lambda _plan: mutated)
        mutated_check = check_of(document, "price_timing")
        self.assertEqual(mutated_check["status"], "fail", mutated_check["detail"])
        problems = mutated_check["evidence"]["problems"]
        self.assertEqual([problem["code"] for problem in problems], ["STALE_OR_WRONG_SP"])
        problem = problems[0]
        self.assertEqual((problem["ticket_id"], problem["play"], problem["outcome"]),
                         ("htft_003", "BQC", "平负"))
        self.assertAlmostEqual(problem["plan_sp"], 6.35, 9)
        self.assertAlmostEqual(problem["snapshot_sp"], 4.90, 9)
        self.assertGreater(problem["delta"], 1.0)
        self.assertEqual(document["failed"], ["price_timing"])
        self.assertEqual(document["exit_code"], 2)

    def test_gating_holds(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "gating")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["purchase_recommendations"], [])
        self.assertEqual(evidence["relative_shortlist"], [])
        self.assertEqual(evidence["rows_purchase_eligible_true"], [])
        self.assertEqual(evidence["probability_promotion"],
                         "locked_until_out_of_sample_validation")
        self.assertEqual(evidence["trust_probability_promotion"],
                         "locked_until_out_of_sample_validation")
        mentor = json.loads(MENTOR.read_text(encoding="utf-8"))
        self.assertEqual(evidence["rows"], len(mentor["rows"]))
        self.assertTrue(all(row["purchase_eligible"] is False for row in mentor["rows"]))

    def test_bqc_reference_separation_keeps_the_shadow_blocked(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "bqc_reference_separation")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        for ticket_id in ("htft_003", "single_008"):
            record = evidence[ticket_id]
            self.assertEqual(sorted(record["probability_scopes"]),
                             sorted(regression.BQC_SCOPES))
            shadow = next(calc for calc in record["calculations"]
                          if calc["probability_scope"] == "team_model_shadow")
            self.assertEqual(shadow["calculation_status"], "blocked")
            self.assertFalse(shadow["has_scenario_metrics"])
            self.assertEqual(shadow["models"], [])
            self.assertIn("half_time_parameter_artifact",
                          [item["input"] for item in shadow["missing_inputs"]])
            external = next(calc for calc in record["calculations"]
                            if calc["probability_scope"] == "external_market_reference")
            self_reference = next(calc for calc in record["calculations"]
                                  if calc["probability_scope"] == "sporttery_self_reference")
            self.assertNotAlmostEqual(external["scenario_hit_probability"],
                                      self_reference["scenario_hit_probability"], 9)
            for calc in record["calculations"]:
                self.assertIs(calc["purchase_eligible"], False)
        self.assertEqual(evidence["problems"], [])

    def test_correlation_exposure_and_the_wrong_narrative_self_test(self):
        require_artifacts(self)
        check = check_of(baseline_document(), "correlation_exposure")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["shared_matches"], ["周四003", "周四005"])
        self.assertEqual(evidence["shared"]["周四003"]["tickets"],
                         ["combo3_003_011", "htft_003"])
        self.assertEqual(evidence["shared"]["周四005"]["tickets"],
                         ["combo2_009_005", "zhanying_005"])
        self.assertEqual(evidence["shared"]["周四003"]["cost_at_risk_cents"], 800)
        self.assertEqual(evidence["shared"]["周四005"]["cost_at_risk_cents"], 800)
        cases = evidence["narrative_self_test"]["cases"]
        wrong, corrected = cases[0], cases[1]
        self.assertEqual(wrong["narrative"], "2.0 里的 003")
        self.assertEqual(wrong["observed"], "contradiction")
        self.assertEqual(wrong["contradictions"][0]["claimed_match_key"], "3")
        self.assertEqual(wrong["contradictions"][0]["actual_match_keys"], ["5", "9"])
        self.assertEqual(corrected["narrative"], "2.0 是 009 胜 + 005 双平")
        self.assertEqual(corrected["observed"], "ok")
        self.assertEqual(corrected["contradictions"], [])
        self.assertTrue(all(case["ok"] for case in cases))
        for match_id, record in evidence["review_cross_check"].items():
            self.assertTrue(record["agrees"], match_id)
        plan = regression.load_json(PLAN)
        self.assertEqual(regression.narrative_check(plan, "2.0 不含 003")["status"], "ok")
        self.assertEqual(regression.narrative_check(plan, "3.0 是 003 负 + 011 胜")["status"],
                         "ok")

    def test_no_mutation_and_the_harness_is_read_only(self):
        require_artifacts(self)
        paths = regression.collect_paths(PLAN, ANNOTATIONS, EVIDENCE, SNAPSHOT, REPORTS)
        self.assertGreater(len(paths), 60)
        before = {str(path): regression.file_sha256(path) for path in paths}
        check = check_of(baseline_document(), "no_mutation")
        self.assertEqual(check["status"], "pass", check["detail"])
        evidence = check["evidence"]
        self.assertEqual(evidence["changed"], [])
        self.assertEqual(evidence["removed"], [])
        self.assertEqual(evidence["added"], [])
        after = {str(path): regression.file_sha256(path) for path in paths}
        self.assertEqual(before, after)
        self.assertEqual(evidence["artifacts_hashed"], len(paths))
        self.assertTrue(regression.is_protected(PLAN))
        self.assertTrue(regression.is_protected(MENTOR))
        self.assertFalse(regression.is_protected(
            ROOT / "reports/research/v3/artifacts/snapshot_regression_20261126.json"))

    def test_cli_exit_code_semantics(self):
        require_artifacts(self)
        with tempfile.TemporaryDirectory() as directory:
            passing = Path(directory) / "pass.json"
            completed = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--out", str(passing)],
                cwd=str(ROOT), capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr[-400:])
            payload = json.loads(passing.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["exit_code"], 0)
            self.assertEqual(payload["mode"], "offline_replay_only")
            self.assertEqual(payload["failed"], [])
            self.assertEqual(payload["blocked"], [])

            plan = regression.load_json(PLAN)
            mutated = mutate_sp(plan, "combo3_003_011", 0, 1.90)
            temp_plan = Path(directory) / "plan.json"
            temp_plan.write_text(json.dumps(mutated, ensure_ascii=False), encoding="utf-8")
            failing = Path(directory) / "fail.json"
            completed = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--plan", str(temp_plan),
                 "--out", str(failing)], cwd=str(ROOT), capture_output=True, text=True)
            self.assertEqual(completed.returncode, 2, completed.stderr[-400:])
            payload = json.loads(failing.read_text(encoding="utf-8"))

            # A frozen directory is evidence, never scratch space.
            refused_path = PLAN.parent / "should_not_exist.json"
            self.assertFalse(refused_path.exists())
            refused = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--out", str(refused_path)],
                cwd=str(ROOT), capture_output=True, text=True)
            self.assertEqual(refused.returncode, 2, refused.stderr[-400:])
            self.assertFalse(refused_path.exists(), "the harness refused but still wrote it")
            refused_document = regression.run(
                str(PLAN), str(ANNOTATIONS), str(EVIDENCE), str(SNAPSHOT), str(REPORTS),
                out=refused_path)
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(payload["failed"], ["price_timing"])
        self.assertEqual(payload["blocked"], [])
        problem = [check for check in payload["checks"]
                   if check["id"] == "price_timing"][0]["evidence"]["problems"][0]
        self.assertEqual((problem["ticket_id"], problem["match_id"], problem["outcome"]),
                         ("combo3_003_011", "周四003", "客胜"))
        self.assertAlmostEqual(problem["plan_sp"], 1.90, 9)
        self.assertAlmostEqual(problem["snapshot_sp"], 2.20, 9)
        self.assertEqual(refused_document["failed"], ["no_mutation"])
        self.assertEqual(
            [p["code"] for p in check_of(refused_document, "no_mutation")["evidence"]
             ["problems"]], ["OUTPUT_PATH_IS_PROTECTED"])
        self.assertIsNone(refused_document["artifacts"]["output"])
        self.assertEqual(refused_document["artifacts"]["output_refused"],
                         "data/local_sporttery/should_not_exist.json")


if __name__ == "__main__":
    unittest.main()
