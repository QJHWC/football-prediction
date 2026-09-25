"""Synthetic-only validation oracles; no legacy data, network or ledger IO."""

import ast
import copy
import json
import math
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_validation as validation
sys.path.pop(0)

HASH = "a" * 64
AS_OF = "2026-02-03T00:00:00Z"


def receipt():
    return {"protocol_id": "synthetic-protocol", "sha256": HASH,
            "data_known_at": "2025-12-30T00:00:00Z", "training_cutoff": "2026-01-01T00:00:00Z",
            "fit_at": "2026-01-01T01:00:00Z"}


def record(day=10, *, rid=None, match=None, p=0.6, outcome="yes"):
    date = f"2026-01-{day:02d}"
    mid = match or f"canonical-match-{day}"
    return {"record_id": rid or f"record-{day}", "poster_id": rid or f"poster-{day}",
            "decision_at": date + "T10:00:00Z", "sales_date": date, "match_ids": [mid],
            "kickoffs": {mid: date + "T12:00:00Z"}, "scope": "regulation_90", "target": "SPF_home",
            "probabilities": {"yes": p, "no": 1 - p}, "outcome": outcome, "label_status": "final",
            "label_known_at": date + "T15:00:00Z", "base_bets": 1,
            "pit": {"snapshot_sha256": HASH, "features": [{"id": "stats", "sha256": HASH,
                "data_at": date + "T07:00:00Z", "published_at": date + "T08:00:00Z",
                "first_seen_at": date + "T08:30:00Z", "fetched_at": date + "T09:00:00Z"}],
                "fits": {"model": receipt(), "policy": receipt()}}}


def protocol():
    return {"id": "synthetic-protocol", "registration_sha256": HASH,
            "registered_at": "2025-12-01T00:00:00Z", "train_end": "2026-01-04T00:00:00Z",
            "calibration_end": "2026-01-09T00:00:00Z", "test_start": "2026-01-10T00:00:00Z",
            "test_end": "2026-02-01T00:00:00Z", "evaluation_as_of": AS_OF,
            "block_length_days": 1, "block_length_selected_at": "2026-01-02T00:00:00Z",
            "block_length_source": "train", "min_effective_blocks": 4, "test_used_for_tuning": False}


def compared_rows():
    a = [record(day, p=0.7 + 0.01 * (day % 3)) for day in range(10, 22)]
    b = copy.deepcopy(a)
    for row in b:
        row["probabilities"] = {"yes": 0.5, "no": 0.5}
    return a, b


class PITTests(unittest.TestCase):
    def reject(self, row, message=None):
        with self.assertRaises(validation.ValidationError) as raised:
            validation.validate_pit(row, as_of=AS_OF)
        if message:
            self.assertIn(message, str(raised.exception))

    def test_valid_receipt_and_input_unchanged(self):
        row = record()
        before = copy.deepcopy(row)
        self.assertEqual(validation.validate_pit(row, as_of=AS_OF)["status"], "verified")
        self.assertEqual(row, before)

    def test_every_missing_pit_time_fails_closed(self):
        for key in ("data_at", "published_at", "first_seen_at", "fetched_at"):
            row = record()
            del row["pit"]["features"][0][key]
            self.reject(row)
        for field in ("model", "policy"):
            row = record()
            del row["pit"]["fits"][field]
            self.reject(row)

    def test_future_and_backfilled_features_rejected(self):
        for key in ("data_at", "published_at", "first_seen_at", "fetched_at"):
            row = record()
            row["pit"]["features"][0][key] = "2026-01-11T00:00:00Z"
            self.reject(row, "FEATURE_TIME_LEAKAGE")

    def test_all_fit_chain_roles_checked(self):
        for role in ("model", "policy", "calibration", "pressure"):
            row = record()
            row["pit"]["fits"][role] = receipt()
            row["pit"]["fits"][role]["fit_at"] = "2026-01-11T00:00:00Z"
            self.reject(row, "FIT_TIME_LEAKAGE")

    def test_fit_data_after_cutoff_rejected(self):
        row = record()
        row["pit"]["fits"]["model"]["data_known_at"] = "2026-01-02T00:00:00Z"
        self.reject(row, "FIT_TIME_LEAKAGE")

    def test_naive_time_scope_or_live_label_rejected(self):
        for key, val in (("decision_at", "2026-01-10T10:00:00"), ("scope", "advance"),
                         ("label_status", "inplay")):
            row = record()
            row[key] = val
            self.reject(row)

    def test_parlay_cannot_use_information_after_any_leg_kicks_off(self):
        row = record()
        row["match_ids"].append("earlier-leg")
        row["kickoffs"]["earlier-leg"] = "2026-01-10T09:59:59Z"
        self.reject(row, "DECISION_AFTER_FIRST_KICKOFF")

    def test_missing_or_duplicate_match_ids_rejected(self):
        row = record()
        row["match_ids"].append(row["match_ids"][0])
        self.reject(row)
        row = record()
        row["kickoffs"] = {}
        self.reject(row)

    def test_unknown_label_as_of_rejected(self):
        with self.assertRaisesRegex(validation.ValidationError, "LABEL_NOT_KNOWN_AS_OF"):
            validation.validate_pit(record(), as_of="2026-01-10T14:00:00Z")

    def test_distribution_numeric_guards(self):
        for probs in ({"yes": 0.5}, {"yes": 0.2, "no": 0.2}, {"yes": -0.1, "no": 1.1},
                      {"yes": float("nan"), "no": 0.5}, {"yes": True, "no": 0}):
            row = record()
            row["probabilities"] = probs
            self.reject(row)


class SplitTests(unittest.TestCase):
    def split(self, rows, **kwargs):
        return validation.temporal_split(rows, train=("2026-01-01T00:00:00Z", "2026-01-04T00:00:00Z"),
            calibration=("2026-01-04T00:00:00Z", "2026-01-09T00:00:00Z"),
            test=("2026-01-09T00:00:00Z", "2026-01-20T00:00:00Z"), evaluation_as_of=AS_OF, **kwargs)

    def test_explicit_splits_and_exclusion(self):
        rows = [record(12), record(2), record(7), record(25)]
        result = self.split(rows)
        self.assertEqual([r["record_id"] for r in result["train"]], ["record-2"])
        self.assertEqual([r["record_id"] for r in result["calibration"]], ["record-7"])
        self.assertEqual([r["record_id"] for r in result["test"]], ["record-12"])
        self.assertEqual(result["excluded_record_ids"], ["record-25"])

    def test_same_game_different_posters_must_not_cross_splits(self):
        first, later = record(2, match="same"), record(12, match="same")
        first["kickoffs"]["same"] = later["kickoffs"]["same"]
        first["label_known_at"] = later["label_known_at"]
        # Label availability is already sufficient to reject this backfilled train row.
        with self.assertRaises(validation.ValidationError):
            self.split([first, later])

    def test_same_match_in_two_splits_even_if_claimed_old_label_is_rejected(self):
        with self.assertRaises(validation.ValidationError):
            self.split([record(2, match="same"), record(12, match="same")])

    def test_same_canonical_game_cannot_have_conflicting_kickoffs(self):
        first, later = record(10, rid="first"), record(10, rid="later")
        later["kickoffs"][later["match_ids"][0]] = "2026-01-10T13:00:00Z"
        with self.assertRaisesRegex(validation.ValidationError, "KICKOFF_CONFLICT"):
            self.split([first, later])

    def test_training_and_calibration_labels_need_cutoff_evidence(self):
        for day, known in ((2, "2026-01-05T00:00:00Z"), (7, "2026-01-10T00:00:00Z")):
            row = record(day)
            row["label_known_at"] = known
            with self.assertRaisesRegex(validation.ValidationError, "LABEL_NOT_KNOWN_AT"):
                self.split([row])

    def test_test_tuning_marks_tainted_not_new_independent_test(self):
        result = self.split([record(10)], test_used_for_tuning=True)
        self.assertTrue(result["tainted"])
        self.assertEqual(result["status"], "tainted")

    def test_overlapping_windows_rejected(self):
        with self.assertRaises(validation.ValidationError):
            validation.temporal_split([], train=("2026-01-01T00:00:00Z", "2026-01-09T00:00:00Z"),
                calibration=("2026-01-08T00:00:00Z", "2026-01-10T00:00:00Z"),
                test=("2026-01-10T00:00:00Z", "2026-01-20T00:00:00Z"), evaluation_as_of=AS_OF)

    def test_rolling_windows_forward_only(self):
        windows = [{"train": ("2026-01-01T00:00:00Z", "2026-01-04T00:00:00Z"),
                    "calibration": ("2026-01-04T00:00:00Z", "2026-01-09T00:00:00Z"),
                    "test": ("2026-01-09T00:00:00Z", "2026-01-15T00:00:00Z")},
                   {"train": ("2026-01-01T00:00:00Z", "2026-01-12T00:00:00Z"),
                    "calibration": ("2026-01-12T00:00:00Z", "2026-01-15T00:00:00Z"),
                    "test": ("2026-01-15T00:00:00Z", "2026-01-20T00:00:00Z")}]
        result = validation.rolling_splits([record(2), record(7), record(10), record(17)],
                                           windows=windows, evaluation_as_of=AS_OF)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[1]["test"][0]["record_id"], "record-17")
        with self.assertRaises(validation.ValidationError):
            validation.rolling_splits([], windows=list(reversed(windows)), evaluation_as_of=AS_OF)


class ScoreTests(unittest.TestCase):
    def test_brier_logloss_and_reliability_oracle(self):
        row = record(p=0.8)
        result = validation.score_records([row], as_of=AS_OF, bins=5)
        self.assertAlmostEqual(result["brier"], 0.08)
        self.assertAlmostEqual(result["log_loss"], -math.log(0.8))
        observed = [r for r in result["reliability"] if r["label"] == "yes" and r["count"]]
        self.assertEqual(observed[0]["observed_frequency"], 1)

    def test_cost_weighted_roi_not_average_of_ticket_roi(self):
        one, two = record(10), record(11)
        one.update(cost=2, winnings=3.2, refund=0, stake_basis="simulation", recovery_probability=0.5,
                   zero_cash_probability=0.2)
        two.update(cost=8, winnings=0, refund=0, stake_basis="simulation", recovery_probability=0.25,
                   zero_cash_probability=0.75)
        result = validation.score_records([one, two], as_of=AS_OF)["financial"]
        self.assertAlmostEqual(result["cost_weighted_roi"], -0.68)
        self.assertAlmostEqual(result["mean_equal_ticket_roi"], -0.2)
        self.assertAlmostEqual(result["recovery_probability_bias"], 0.1)
        self.assertAlmostEqual(result["zero_cash_probability_bias"], -0.16)
        self.assertEqual(result["max_drawdown_amount"], 8)
        self.assertEqual(result["largest_profit_share"], 1)

    def test_refund_recovers_money_but_is_not_a_hit(self):
        row = record()
        row.update(cost=2, winnings=0, refund=2, stake_basis="simulation")
        result = validation.score_records([row], as_of=AS_OF)["financial"]
        self.assertEqual(result["hit_rate"], 0)
        self.assertEqual(result["cash_recovery_rate"], 1)
        self.assertEqual(result["zero_cash_rate"], 0)
        self.assertEqual(result["cost_weighted_roi"], 0)

    def test_cannot_mix_actual_and_simulated_money(self):
        a, b = record(10), record(11)
        a.update(cost=2, winnings=0, refund=0, stake_basis="simulation")
        b.update(cost=2, winnings=0, refund=0, stake_basis="actual")
        with self.assertRaises(validation.ValidationError):
            validation.score_records([a, b], as_of=AS_OF)

    def test_incomplete_money_is_not_silently_ignored(self):
        row = record()
        row["cost"] = 2
        with self.assertRaises(validation.ValidationError):
            validation.score_records([row], as_of=AS_OF)

    def test_infinite_log_loss_not_clipped_or_serialized_as_nan(self):
        result = validation.score_records([record(p=0)], as_of=AS_OF)
        self.assertIsNone(result["log_loss"])
        self.assertEqual(result["log_loss_status"], "infinite")
        json.dumps(result, allow_nan=False)

    def test_duplicate_record_does_not_inflate_sample_size(self):
        with self.assertRaises(validation.ValidationError):
            validation.score_records([record(), record()], as_of=AS_OF)

    def test_counts_do_not_call_derived_posters_independent_matches(self):
        a, b = record(rid="a"), record(rid="b")
        b["base_bets"] = 3
        result = validation.score_records([a, b], as_of=AS_OF)
        self.assertEqual(result["counts"], {"records": 2, "posters": 2, "matches": 1, "sales_dates": 1, "base_bets": 4})


class ComparisonTests(unittest.TestCase):
    def compare(self, a=None, b=None, **kwargs):
        if a is None:
            a, b = compared_rows()
        return validation.paired_comparison(a, b, protocol=protocol(), bootstrap_samples=200, **kwargs)

    def test_paired_bootstrap_is_reproducible_and_order_independent(self):
        a, b = compared_rows()
        expected = self.compare(a, b, seed=71)
        self.assertEqual(expected, self.compare(list(reversed(a)), list(reversed(b)), seed=71))
        self.assertLess(expected["deltas"]["brier"]["ci"][1], 0)
        self.assertEqual(expected["effective_blocks"], len(a))
        json.dumps(expected, allow_nan=False)

    def test_different_coverage_or_target_cannot_be_paired(self):
        a, b = compared_rows()
        with self.assertRaisesRegex(validation.ValidationError, "COVERAGE"):
            self.compare(a[:-1], b)
        b[0]["target"] = "another_market"
        with self.assertRaisesRegex(validation.ValidationError, "TARGET_OR_TIME"):
            self.compare(a, b)

    def test_different_money_scope_cannot_be_paired(self):
        a, b = compared_rows()
        a[0].update(cost=2, winnings=0, refund=0, stake_basis="simulation")
        b[0].update(cost=20, winnings=0, refund=0, stake_basis="simulation")
        with self.assertRaisesRegex(validation.ValidationError, "MONEY_SCOPE"):
            self.compare(a, b)

    def test_shared_cross_day_matches_join_date_blocks_transitively(self):
        rows = [record(10, match="one"), record(11, match="one"), record(12, match="two")]
        rows[1]["match_ids"].append("two")
        self.assertEqual(validation.dependence_blocks(rows, block_length_days=1), [[0, 1, 2]])

    def test_shared_game_posters_are_one_effective_bootstrap_block(self):
        rows = []
        for day in range(10, 22):
            row = record(day, match="shared")
            row["kickoffs"]["shared"] = "2026-01-22T12:00:00Z"
            row["label_known_at"] = "2026-01-22T15:00:00Z"
            rows.append(row)
        result = self.compare(rows, copy.deepcopy(rows))
        self.assertEqual(result["effective_blocks"], 1)
        self.assertEqual(result["status"], "insufficient")

    def test_insufficient_blocks_have_no_ci(self):
        a, b = compared_rows()
        result = self.compare(a[:2], b[:2])
        self.assertEqual(result["status"], "insufficient")
        self.assertIsNone(result["deltas"])
        self.assertFalse(validation.promotion_gate(result)["promotion_eligible"])

    def test_block_length_must_be_registered_using_training_only(self):
        a, b = compared_rows()
        for changes in ({"block_length_source": "test"}, {"block_length_selected_at": "2026-01-11T00:00:00Z"},
                        {"min_effective_blocks": 1}):
            p = protocol()
            p.update(changes)
            with self.assertRaises(validation.ValidationError):
                validation.paired_comparison(a, b, protocol=p)

    def test_fit_in_test_window_fails_even_before_own_decision(self):
        a, b = compared_rows()
        a[-1]["pit"]["fits"]["model"]["training_cutoff"] = "2026-01-15T00:00:00Z"
        a[-1]["pit"]["fits"]["model"]["fit_at"] = "2026-01-15T01:00:00Z"
        with self.assertRaisesRegex(validation.ValidationError, "FIT_ACCESSED_TEST_WINDOW"):
            self.compare(a, b)

    def test_test_reuse_stays_tainted(self):
        a, b = compared_rows()
        for changes in ({"test_used_for_tuning": True}, {"test_accesses": [{"purpose": "tune"}]}):
            p = protocol()
            p.update(changes)
            result = validation.paired_comparison(a, b, protocol=p, bootstrap_samples=100)
            self.assertEqual(result["status"], "tainted")
            self.assertFalse(validation.promotion_gate(result)["promotion_eligible"])

    def test_nonfinite_loss_cannot_get_finite_ci(self):
        a, b = compared_rows()
        a[0]["probabilities"] = {"yes": 0, "no": 1}
        result = self.compare(a, b)
        self.assertEqual(result["status"], "insufficient")
        self.assertIsNone(result["deltas"])

    def test_constant_bootstrap_deltas_do_not_fabricate_certainty(self):
        a, b = compared_rows()
        a = copy.deepcopy(b)
        result = self.compare(a, b)
        self.assertEqual(result["status"], "insufficient")
        self.assertIsNone(result["deltas"])
        self.assertIn("DEGENERATE_RESAMPLE_DISTRIBUTION", result["reasons"])

    def test_positive_roi_and_119_tests_are_not_promotion_evidence(self):
        gate = validation.promotion_gate(self.compare(), evidence={"tests_passed": 119, "roi": 1.0})
        self.assertFalse(gate["promotion_eligible"])
        self.assertEqual(gate["mode"], "shadow")

    def test_missing_comparison_is_fail_closed(self):
        for value in ({}, None, [], "unverified"):
            gate = validation.promotion_gate(value)
            self.assertFalse(gate["promotion_eligible"])
            self.assertEqual(gate["decision"], "remain_shadow")

    def test_even_complete_review_never_automatically_activates(self):
        report = self.compare()
        receipt = {"status": "passed", "sha256": HASH, "comparison_sha256": validation.fingerprint(report),
                   "reviewed_at": AS_OF}
        evidence = {k: receipt for k in ("engineering_checks", "settlement_rules", "calibration", "stability",
                                         "scope_coverage", "independent_test")}
        gate = validation.promotion_gate(report, evidence=evidence)
        self.assertTrue(gate["promotion_eligible"])
        self.assertEqual(gate["decision"], "eligible_for_manual_release")
        self.assertFalse(gate["automatic_activation"])
        self.assertFalse(gate["profitability_proven"])
        evidence["stability"] = {**receipt, "comparison_sha256": "b" * 64}
        self.assertFalse(validation.promotion_gate(report, evidence=evidence)["promotion_eligible"])
        evidence["stability"] = {**receipt, "reviewed_at": "2026-01-01T00:00:00Z"}
        self.assertFalse(validation.promotion_gate(report, evidence=evidence)["promotion_eligible"])

    def test_ranking_sensitivity_never_fills_or_promotes_missing_posters(self):
        result = validation.ranking_stability({"central": ["single", "two_three"], "stress": ["two_three"],
                                              "without_source": []}, reference="central")
        single = next(row for row in result["details"] if row["poster_id"] == "single")
        self.assertEqual(single["missing_scenarios"], ["stress", "without_source"])
        self.assertFalse(single["stable_position"])
        self.assertEqual(result["purchase_recommendations"], [])

    def test_modules_have_only_stdlib_and_owned_pure_module_imports(self):
        allowed = {"__future__", "hashlib", "json", "math", "random", "collections", "datetime", "sporttery_validation"}
        for filename in ("sporttery_validation.py", "sporttery_team_model.py"):
            tree = ast.parse((SCRIPTS / filename).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertTrue(all(alias.name.split(".")[0] in allowed for alias in node.names))
                elif isinstance(node, ast.ImportFrom):
                    self.assertIn(node.module.split(".")[0], allowed)
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, {"open", "eval", "exec", "__import__"})


if __name__ == "__main__":
    unittest.main()
