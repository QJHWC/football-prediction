"""Offline tests; all histories and comparisons are synthetic."""

import ast
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
from fractions import Fraction
import importlib.util
from itertools import combinations, product
import json
import math
from pathlib import Path
import random
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dlt_statistics.py"
SPEC = importlib.util.spec_from_file_location("dlt_statistics", SCRIPT)
stats = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stats)


def history(n=200, seed=8128):
    rng, counters, result = random.Random(seed), {}, []
    for i in range(n):
        day = date(2007, 1, 1) + timedelta(days=3 * i)
        counters[day.year] = counters.get(day.year, 0) + 1
        result.append({"issue": f"{day.year % 100:02}{counters[day.year]:03}",
                       "date": day.isoformat(),
                       "front": sorted(rng.sample(range(1, 36), 5)),
                       "back": sorted(rng.sample(range(1, 13), 2))})
    return result


def paired(n):
    return [{"issue": row["issue"], "date": row["date"],
             "differences": {"delta": float(i % 13 - 6), "twice": float(2 * (i % 13 - 6))}}
            for i, row in enumerate(history(n))]


def indexed_tests(result):
    return {test["id"]: test for test in result["tests"]}


def reference_scores(draws):
    """Independent Counter/Fraction oracle, not the implementation's masks/LCM."""
    n = len(draws)
    counters, pair_counters, overlap_counters = [], [], []
    for key in ("front", "back"):
        counters.append(Counter(x for row in draws for x in row[key]))
        pair_counters.append(Counter(pair for row in draws for pair in combinations(sorted(row[key]), 2)))
        overlap_counters.append(Counter(len(set(a[key]) & set(b[key])) for a, b in zip(draws, draws[1:])))
    scores = [sum(c * c for c in counts.values()) for counts in counters + pair_counters]
    for counts, N, k in zip(overlap_counters, (35, 12), (5, 2)):
        scores.append(sum(Fraction(c * c, math.comb(k, r) * math.comb(N - k, k - r))
                          for r, c in counts.items()))
    cross = Counter((f, b) for row in draws for f in row["front"] for b in row["back"])
    scores.append(sum((n * cross[f, b] - counters[0][f] * counters[1][b]) ** 2
                      for f in range(1, 36) for b in range(1, 13)))
    return scores


class BaselineTests(unittest.TestCase):
    def test_small_space_exact_enumeration_all_positions(self):
        for N in range(1, 9):
            for k in range(1, N + 1):
                outcomes = list(combinations(range(1, N + 1), k))
                for position in range(1, k + 1):
                    counts = Counter(draw[position - 1] for draw in outcomes)
                    actual = stats.order_statistic_baseline(N, k, position)
                    self.assertEqual(len(actual), N)
                    self.assertAlmostEqual(sum(actual), 1.0)
                    for number, probability in enumerate(actual, 1):
                        self.assertEqual(probability, counts[number] / len(outcomes))

    def test_dlt_positions_are_not_uniform_or_independent(self):
        for N, k in ((35, 5), (12, 2)):
            probabilities = [stats.order_statistic_baseline(N, k, p) for p in range(1, k + 1)]
            self.assertNotEqual(probabilities[0], [1 / N] * N)
            for number in range(N):
                self.assertAlmostEqual(sum(p[number] for p in probabilities), k / N)
            for position, p in enumerate(probabilities, 1):
                self.assertAlmostEqual(sum((i + 1) * value for i, value in enumerate(p)),
                                       position * (N + 1) / (k + 1))
                self.assertEqual(p[:position - 1], [0.0] * (position - 1))
                self.assertAlmostEqual(sum(p), 1.0)
        self.assertEqual(stats.order_statistic_baseline(4, 4, 2), [0.0, 1.0, 0.0, 0.0])

    def test_invalid_arguments(self):
        for args in ((0, 1, 1), (5, 0, 1), (5, 6, 1), (5, 2, 0), (5, 2, 3),
                     (5, 2, True), (5.0, 2, 1), (5, -2, 1)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                stats.order_statistic_baseline(*args)

    def test_overlap_reference_exhaustive_not_independent_balls(self):
        reference = stats._BACK_OVERLAP
        outcomes = list(combinations(range(12), 2))
        frequencies = Counter(len(set(a) & set(b)) for a, b in product(outcomes, repeat=2))
        self.assertEqual([frequencies[r] for r in range(3)], [2970, 1320, 66])
        for r, numerator in enumerate(reference[0]):
            self.assertEqual(Fraction(numerator, reference[1]), Fraction(frequencies[r], len(outcomes) ** 2))
        self.assertNotEqual(Fraction(reference[0][2], reference[1]), Fraction(2, 12) ** 2)


class HolmAndMonteCarloTests(unittest.TestCase):
    def test_holm_stepdown_monotonicity_original_order(self):
        self.assertEqual(stats.holm_adjust([0.01, 0.04, 0.03]), [0.03, 0.06, 0.06])
        self.assertEqual(stats.holm_adjust([0.9, 0.8, 1.0]), [1.0, 1.0, 1.0])
        self.assertEqual(stats.holm_adjust([0.01, 0.01, 0.5]), [0.03, 0.03, 0.5])
        self.assertEqual(stats.holm_adjust([0.0, 1.0]), [0.0, 1.0])

    def test_missing_tests_do_not_shrink_family(self):
        self.assertEqual(stats.holm_adjust([0.01, None, 0.02]), [0.03, None, 0.04])
        self.assertEqual(stats.holm_adjust([None, None]), [None, None])
        self.assertEqual(stats.holm_adjust([]), [])

    def test_invalid_p_values(self):
        for p in (-0.001, 1.001, float("inf"), float("nan"), True, "0.05"):
            with self.subTest(p=p), self.assertRaises(ValueError):
                stats.holm_adjust([p])

    def test_plus_one_and_nonzero_boundary_error(self):
        for extreme in (0, 1, 40, 998, 999):
            result = stats._mc_error(extreme, 999)
            self.assertEqual(result["p_value"], (1 + extreme) / 1000)
            self.assertGreater(result["mc_standard_error"], 0)
            lo, hi = result["mc_tail_probability_interval_95"]
            self.assertLess(hi - lo, 0.1)
            self.assertGreater(hi - lo, 0)
            self.assertLessEqual(lo, extreme / 999 + 1e-14)
            self.assertGreaterEqual(hi, extreme / 999 - 1e-14)
            self.assertAlmostEqual(result["mc_p_value_interval_95"][0], (1 + 999 * lo) / 1000)
        self.assertEqual(stats._mc_error(0, 999)["p_value"], 0.001)


class AuditTests(unittest.TestCase):
    def test_independent_oracle_replays_entire_without_replacement_null(self):
        rows, seed, replicates = history(9), 71, 79
        original = reference_scores(rows)
        extremes = [0] * 7
        rng = random.Random(seed)
        for _ in range(replicates):
            null = [{"front": rng.sample(range(1, 36), 5), "back": rng.sample(range(1, 13), 2)}
                    for _ in rows]
            observed = reference_scores(null)
            extremes = [e + (a >= b) for e, a, b in zip(extremes, observed, original)]
        result = stats.audit_history(rows, seed, replicates)
        for test, extreme in zip(result["tests"], extremes):
            self.assertEqual(test["extreme_count"], extreme)
            self.assertEqual(test["p_value"], (1 + extreme) / (replicates + 1))

    def test_ties_are_extreme_inclusive(self):
        rows = history(3)
        for row in rows:
            row.update(front=[1, 2, 3, 4, 5], back=[1, 2])
        class RepeatedDraw:
            def sample(self, population, k):
                return list(population)[:k]
        with patch.object(stats.random, "Random", return_value=RepeatedDraw()):
            result = stats.audit_history(rows, replicates=13)
        for test in result["tests"]:
            self.assertEqual(test["extreme_count"], 13)
            self.assertEqual(test["p_value"], 1.0)

    def test_observed_statistics_match_direct_formulas(self):
        result = stats.audit_history(history(27), replicates=3)
        tests = indexed_tests(result)
        for zone in ("front", "back"):
            data = result["observed"][zone]
            for suffix, counts, expected in (
                    ("frequency", data["single_counts"], data["single_expected"]),
                    ("pairs", [p["count"] for p in data["pair_counts"]], data["pair_expected"]),
                    ("adjacent_overlap", data["adjacent_overlap_counts"], data["adjacent_overlap_expected"])):
                expectations = expected if isinstance(expected, list) else [expected] * len(counts)
                oracle = math.fsum((c - e) ** 2 / e for c, e in zip(counts, expectations))
                self.assertAlmostEqual(tests[zone + "_" + suffix]["statistic"], oracle, places=8)
        n = result["n_draws"]
        front = result["observed"]["front"]["single_counts"]
        back = result["observed"]["back"]["single_counts"]
        cross = result["observed"]["cross_zone_counts"]
        oracle = math.fsum((cross[x][y] - front[x] * back[y] / n) ** 2
                          for x in range(35) for y in range(12)) / (n * (5/35) * (30/35) * (2/12) * (10/12))
        self.assertAlmostEqual(tests["cross_zone_relationship"]["statistic"], oracle, places=8)
        self.assertEqual(sum(front), 27 * 5)
        self.assertEqual(sum(back), 27 * 2)
        self.assertEqual(sum(map(sum, cross)), 27 * 10)
        self.assertEqual(sum(p["count"] for p in result["observed"]["front"]["pair_counts"]), 27 * 10)

    def test_synthetic_strong_frequency_and_temporal_bias(self):
        rows = history(210)
        for row in rows:
            row.update(front=[1, 2, 3, 4, 5], back=[1, 2])
        result = stats.audit_history(rows, seed=43, replicates=199)
        tests = indexed_tests(result)
        for key in ("front_frequency", "back_frequency", "front_pairs", "back_pairs",
                    "front_adjacent_overlap", "back_adjacent_overlap"):
            self.assertTrue(tests[key]["reject_null"], key)
        self.assertEqual(result["conclusion"], "ANOMALY_REQUIRES_INVESTIGATION")
        self.assertFalse(result["predictability_established"])
        self.assertFalse(result["automatic_weight_change"])
        self.assertFalse(result["randomness_proven"])

    def test_synthetic_pair_bias_with_balanced_front_marginals(self):
        rows = history(210)
        for i, row in enumerate(rows):
            row["front"] = list(range(5 * (i % 7) + 1, 5 * (i % 7) + 6))
        tests = indexed_tests(stats.audit_history(rows, seed=21, replicates=199))
        self.assertEqual(tests["front_frequency"]["p_value"], 1.0)
        self.assertTrue(tests["front_pairs"]["reject_null"])

    def test_synthetic_zone_dependence_uniform_zone_marginals(self):
        rows = history(350)
        rng = random.Random(123)
        for row in rows:
            # P(back contains 1)=1/7 + (6/7)*(1/36)=1/6, but it is
            # strongly related to front membership. Each zone alone is fair.
            if 1 in row["front"] or rng.randrange(36) == 0:
                row["back"] = [1, rng.randrange(2, 13)]
            else:
                row["back"] = sorted(rng.sample(range(2, 13), 2))
        tests = indexed_tests(stats.audit_history(rows, seed=12, replicates=199))
        self.assertTrue(tests["cross_zone_relationship"]["reject_null"])

    def test_prespecified_uniform_ensemble_not_automatically_abnormal(self):
        rejections = 0
        for data_seed in range(12):
            result = stats.audit_history(history(80, data_seed), seed=953, replicates=199)
            rejections += any(t["reject_null"] for t in result["tests"])
            self.assertFalse(result["randomness_proven"])
            for test in result["tests"]:
                self.assertGreater(test["p_value"], 0)
                self.assertLessEqual(test["p_value"], 1)
        # A broad regression guard, not an empirical proof of exact test size.
        self.assertLessEqual(rejections, 4)

    def test_replay_protocol_is_fixed_and_json_is_strict(self):
        rows = history(12)
        original = deepcopy(rows)
        a = stats.audit_history(rows, seed=99, replicates=19)
        b = stats.audit_history(rows, seed=99, replicates=19)
        self.assertEqual(a, b)
        self.assertEqual(rows, original)
        self.assertEqual(json.loads(json.dumps(a, allow_nan=False)), a)
        tiny = stats.audit_history([], seed=4, replicates=1)
        self.assertEqual(a["protocol"], tiny["protocol"])
        self.assertEqual(a["protocol_sha256"], tiny["protocol_sha256"])
        self.assertFalse(a["calibration"]["resolution_allows_holm_rejection"])
        self.assertEqual(len(a["tests"]), 7)
        a["protocol"]["test_family"].clear()
        self.assertEqual(len(stats.audit_history([], replicates=1)["protocol"]["test_family"]), 7)

    def test_too_few_rows_have_no_invented_statistics(self):
        for n in (0, 1):
            result = stats.audit_history(history(n), replicates=1)
            self.assertEqual(result["status"], "INSUFFICIENT_DATA")
            for test in result["tests"]:
                for key in ("statistic", "p_value", "p_value_holm", "reject_null", "extreme_count",
                            "mc_standard_error", "mc_tail_probability_interval_95"):
                    self.assertIsNone(test[key])
                self.assertEqual(test["replicates_used"], 0)
            json.dumps(result, allow_nan=False)

    def test_gaps_and_year_boundaries_are_not_called_adjacent(self):
        rows = [dict(r, issue=issue, date=day) for r, issue, day in zip(history(4),
                ("07151", "07153", "08001", "08002"),
                ("2007-12-26", "2007-12-31", "2008-01-03", "2008-01-05"))]
        result = stats.audit_history(rows, replicates=5)
        self.assertEqual(result["eligible_adjacent_pairs"], 1)
        self.assertEqual([x["reason"] for x in result["excluded_adjacent_pairs"]],
                         ["ISSUE_GAP", "YEAR_BOUNDARY_UNVERIFIED"])
        self.assertEqual(sum(result["observed"]["front"]["adjacent_overlap_counts"]), 1)
        no_edges = stats.audit_history(rows[:3], replicates=5)
        self.assertEqual(no_edges["status"], "PARTIAL")
        self.assertIsNone(indexed_tests(no_edges)["front_adjacent_overlap"]["p_value"])
        self.assertEqual(no_edges["protocol"]["family_size"], 7)


class ValidationAndPurityTests(unittest.TestCase):
    def test_complete_history_validation_no_repair(self):
        changes = ({"front": [2, 1, 3, 4, 5]}, {"front": [1, 2, 3, 4, 4]},
                   {"front": [True, 2, 3, 4, 5]}, {"front": [1, 2, 3, 4, 36]},
                   {"front": [1, 2, 3, 4, 5.0]}, {"front": [1, 2, 3, 4]},
                   {"back": [2, 1]}, {"back": [0, 1]}, {"back": [1, 13]},
                   {"issue": "07000"}, {"issue": "07A01"}, {"issue": "08001"},
                   {"date": "20070101"}, {"date": "2007-02-30"}, {"date": None})
        for change in changes:
            rows = history(3)
            rows[1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                stats.audit_history(rows, replicates=1)
        for rows in (list(reversed(history(3))), history(1) * 2, [{"issue": "07001", "date": "2007-01-01"}],
                     [None], {}, "not rows"):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                stats.audit_history(rows, replicates=1)
        same_date = history(2)
        same_date[1]["date"] = same_date[0]["date"]
        with self.assertRaises(ValueError):
            stats.audit_history(same_date, replicates=1)

    def test_invalid_budgets(self):
        for function in (stats.audit_history, stats.paired_block_summary):
            for kwargs in ({"replicates": 0}, {"replicates": -1}, {"replicates": True},
                           {"replicates": 1.5}, {"seed": -1}, {"seed": True}, {"seed": "0"}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    function([], **kwargs)

    def test_functions_do_not_access_files_or_global_rng(self):
        before = random.getstate()
        rows, comparison = history(4), paired(200)
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch.object(Path, "open", side_effect=AssertionError("file access")):
            stats.audit_history(rows, replicates=3)
            stats.paired_block_summary(comparison, replicates=3)
            stats.history_before_target(rows, rows[-1])
            stats.check_temporal_isolation(rows[:1], rows[1:2], rows[2:])
        self.assertEqual(before, random.getstate())

    def test_core_imports_are_only_allowed_standard_library(self):
        tree = ast.parse(SCRIPT.read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertLessEqual(imported, {"collections.abc", "datetime", "hashlib", "itertools",
                                       "json", "math", "random", "re", "sys"})

    def test_clean_process_no_site_packages_and_hash_seed_replay(self):
        code = (f"import runpy,json; m=runpy.run_path({str(SCRIPT)!r}); "
                f"print(json.dumps(m['audit_history']({history(7)!r}, seed=17, replicates=9),"
                "sort_keys=True,allow_nan=False))")
        outputs = [subprocess.check_output([sys.executable, "-B", "-S", "-c", code],
                                           env={"PYTHONHASHSEED": hash_seed})
                   for hash_seed in ("1", "934")]
        self.assertEqual(*outputs)


class PairedBlockTests(unittest.TestCase):
    def test_same_draw_seeds_are_collapsed_before_any_interval(self):
        one_per_draw = paired(210)
        seeded = []
        for row in one_per_draw:
            for seed, offset in enumerate((-3, -1, 1, 3)):
                seeded.append(dict(row, seed=seed, differences={
                    key: value + offset for key, value in row["differences"].items()}))
        a = stats.paired_block_summary(one_per_draw, seed=987, replicates=79)
        b = stats.paired_block_summary(seeded, seed=987, replicates=79)
        self.assertEqual(b["n_draws"], 210)
        self.assertEqual(b["n_input_rows"], 840)
        self.assertEqual(b["seed_replicates_per_draw"], 4)
        self.assertEqual(a["mean_paired_difference"], b["mean_paired_difference"])
        self.assertEqual(a["blocks"], b["blocks"])
        self.assertIsNone(b["effective_independent_samples"])
        self.assertFalse(b["advantage_established"])

    def test_thousand_seeds_on_one_draw_still_one_observation(self):
        row = paired(1)[0]
        result = stats.paired_block_summary([dict(row, seed=i) for i in range(1000)], replicates=99)
        self.assertEqual(result["n_draws"], 1)
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")
        for block in result["blocks"]:
            self.assertIsNone(block["intervals"]["delta"])

    def test_fixed_lengths_and_precise_sample_boundaries(self):
        for n, available in ((0, ()), (1, ()), (99, ()), (100, (50,)), (199, (50,)),
                             (200, (100, 50)), (399, (100, 50)), (400, (100, 50, 200))):
            with self.subTest(n=n):
                result = stats.paired_block_summary(paired(n), replicates=19)
                self.assertEqual(result["block_lengths"], [100, 50, 200])
                self.assertEqual(result["default_block_length"], 100)
                for block in result["blocks"]:
                    self.assertEqual(block["complete_blocks"], n // block["block_length"])
                    self.assertEqual(block["status"] == "COMPUTED", block["block_length"] in available)
                    for interval in block["intervals"].values():
                        if block["block_length"] not in available:
                            self.assertIsNone(interval)
                if n == 0:
                    self.assertIsNone(result["mean_paired_difference"])
                json.dumps(result, allow_nan=False)

    def test_single_bootstrap_replicate_has_null_interval(self):
        result = stats.paired_block_summary(paired(400), replicates=1)
        for block in result["blocks"]:
            self.assertEqual(block["status"], "INSUFFICIENT_REPLICATES")
            self.assertIsNone(block["intervals"]["delta"])

    def test_all_metrics_share_blocks_and_replay(self):
        rows = paired(421)
        original = deepcopy(rows)
        a = stats.paired_block_summary(rows, seed=765, replicates=99)
        self.assertEqual(a, stats.paired_block_summary(rows, seed=765, replicates=99))
        self.assertEqual(rows, original)
        for block in a["blocks"]:
            for x, y in zip(block["intervals"]["delta"], block["intervals"]["twice"]):
                self.assertEqual(2 * x, y)
        self.assertEqual(json.loads(json.dumps(a, allow_nan=False)), a)

    def test_full_size_29_metrics_share_blocks_without_metric_selection_effect(self):
        rows = [{"issue": row["issue"], "date": row["date"],
                 "differences": {f"metric_{j:02}": float((j - 14) * (i % 13 - 6))
                                 for j in range(29)}}
                for i, row in enumerate(history(2821))]
        result = stats.paired_block_summary(rows, seed=17, replicates=999)
        single = stats.paired_block_summary(
            [dict(row, differences={"metric_15": row["differences"]["metric_15"]}) for row in rows],
            seed=17, replicates=999)
        self.assertEqual(result["n_draws"], 2821)
        self.assertEqual(len(result["metric_names"]), 29)
        self.assertEqual(result["status"], "OK")
        for block, one_metric in zip(result["blocks"], single["blocks"]):
            base = block["intervals"]["metric_15"]
            self.assertEqual(base, one_metric["intervals"]["metric_15"])
            for j in range(29):
                expected = sorted(x * (j - 14) for x in base)
                actual = block["intervals"][f"metric_{j:02}"]
                for a, b in zip(actual, expected):
                    self.assertAlmostEqual(a, b, places=12)
        json.dumps(result, allow_nan=False)

    def test_naive_draw_block_oracle_including_truncated_last_block(self):
        rows, seed, B = paired(211), 327, 79
        result = stats.paired_block_summary(rows, seed=seed, replicates=B)
        values = [row["differences"]["delta"] for row in rows]
        n = len(values)
        for block in result["blocks"]:
            length = block["block_length"]
            if block["status"] != "COMPUTED":
                continue
            rng = random.Random(f"{stats.VERSION}/paired/{seed}/{length}")
            samples = []
            for _ in range(B):
                resampled = []
                while len(resampled) < n:
                    start = rng.randrange(n)
                    resampled.extend((values[start:] + values[:start])[:length])
                samples.append(math.fsum(resampled[:n]) / n)
            samples.sort()
            for p, actual in zip((0.025, 0.975), block["intervals"]["delta"]):
                location = (B - 1) * p
                low = math.floor(location)
                expected = samples[low] + (samples[low + 1] - samples[low]) * (location - low)
                self.assertAlmostEqual(actual, expected, places=12)

    def test_legacy_input_and_constant_series(self):
        rows = paired(400)
        legacy = [{"issue": r["issue"], "date": r["date"], "weighted_minus_uniform": [2.5, -1.0]}
                  for r in rows]
        result = stats.paired_block_summary(legacy, replicates=19)
        self.assertEqual(result["mean_paired_difference"], {"front_hits": 2.5, "back_hits": -1.0})
        self.assertEqual(result["constant_metrics"], ["back_hits", "front_hits"])
        for block in result["blocks"]:
            self.assertEqual(block["intervals"]["front_hits"], [2.5, 2.5])
            self.assertEqual(block["intervals"]["back_hits"], [-1.0, -1.0])

    def test_duplicate_conflicting_unbalanced_and_unsorted_draws_rejected(self):
        two = paired(2)
        bad_inputs = [two[:1] * 2, list(reversed(two)),
                      [dict(two[0], seed=1), dict(two[0], seed=1)],
                      [dict(two[0], seed=1), two[1]],
                      [dict(two[0], seed=1), dict(two[0], seed=2), dict(two[1], seed=1)],
                      [dict(two[0], seed=1), dict(two[0], seed=2, date="2007-01-02")]]
        for rows in bad_inputs:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                stats.paired_block_summary(rows, replicates=2)

    def test_no_silent_metric_or_failure_filtering(self):
        for value in (float("nan"), float("inf"), None, "1.0", True, 10 ** 1000):
            rows = paired(2)
            rows[-1]["differences"]["delta"] = value
            with self.subTest(value=repr(value)[:40]), self.assertRaises(ValueError):
                stats.paired_block_summary(rows, replicates=2)
        rows = paired(2)
        del rows[-1]["differences"]["delta"]
        with self.assertRaisesRegex(ValueError, "INCONSISTENT_METRICS"):
            stats.paired_block_summary(rows, replicates=2)
        for change in ({"differences": {}}, {"differences": {1: 0.0}},
                       {"weighted_minus_uniform": [1.0, 2.0]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                stats.paired_block_summary([dict(paired(1)[0], **change)], replicates=2)


class TemporalTests(unittest.TestCase):
    def test_future_and_target_ball_changes_leave_prior_selection_unchanged(self):
        rows = history(220)
        target = rows[120]
        before = stats.history_before_target(rows, target)
        expected_audit = stats.audit_history(before, replicates=9)
        for row in rows[120:]:
            row.update(front=[1, 2, 3, 4, 5], back=[1, 2])
        after = stats.history_before_target(rows, target)
        self.assertEqual(before, after)
        self.assertEqual(len(after), 100)
        self.assertEqual(after[0]["issue"], rows[20]["issue"])
        self.assertEqual(expected_audit, stats.audit_history(after, replicates=9))

    def test_all_splits_checked_not_only_final_target(self):
        rows = history(20)
        ok = stats.check_temporal_isolation(rows[:10], rows[10:15], rows[15:])
        self.assertTrue(ok["ok"])
        self.assertFalse(ok["prospective_validity_established"])
        leaky = stats.check_temporal_isolation(rows[:12], rows[10:15], rows[15:])
        self.assertFalse(leaky["ok"])
        self.assertIn("OVERLAPPING_ISSUES", [v["reason"] for v in leaky["violations"]])
        self.assertIn("TEMPORAL_BOUNDARY_LEAK", [v["reason"] for v in leaky["violations"]])
        # Training on a later draw can leak even without duplicated issue IDs.
        no_duplicate = stats.check_temporal_isolation(rows[:10] + rows[14:15], rows[10:14], rows[15:])
        self.assertFalse(no_duplicate["ok"])
        self.assertFalse(stats.check_temporal_isolation(rows[:10], [], rows[15:])["ok"])

    def test_train_selection_is_copy_and_insufficient_history_is_not_padded(self):
        rows = history(4)
        selected = stats.history_before_target(rows, rows[2])
        self.assertEqual(len(selected), 2)
        selected[0]["front"][0] = 999
        self.assertNotEqual(rows[0]["front"][0], 999)
        with self.assertRaises(ValueError):
            stats.history_before_target(rows, rows[2], window=0)


if __name__ == "__main__":
    unittest.main()
