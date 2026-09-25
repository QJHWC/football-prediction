"""Independent enumeration/formula, invariants, replay and budget checks."""

from collections import Counter
from copy import deepcopy
from fractions import Fraction
import hashlib
import importlib.util
from itertools import combinations, product
import json
from math import comb
import os
from pathlib import Path
import random
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dlt_coverage.py"
spec = importlib.util.spec_from_file_location("dlt_coverage_under_test", SCRIPT)
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)

TICKET = {"front": [1, 2, 3, 4, 5], "back": [1, 2]}
BASELINE = [
    TICKET,
    {"front": [1, 6, 7, 8, 9], "back": [1, 3]},
    {"front": [2, 6, 10, 11, 12], "back": [2, 4]},
    {"front": [3, 7, 10, 13, 14], "back": [3, 5]},
    {"front": [4, 8, 11, 13, 15], "back": [4, 6]},
]
EXPECTED_TIERS = {
    (5, 2): 1, (5, 1): 2, (5, 0): 3, (4, 2): 3,
    (4, 1): 4, (4, 0): 5, (3, 2): 5,
    (3, 1): 6, (2, 2): 6,
    (3, 0): 7, (2, 1): 7, (1, 2): 7, (0, 2): 7,
}


def brute_zone(number_sets, population, draw_size):
    masks = [sum(1 << (n - 1) for n in numbers) for numbers in number_sets]
    counts = Counter()
    for draw in combinations(range(population), draw_size):
        draw_mask = sum(1 << n for n in draw)
        counts[tuple((mask & draw_mask).bit_count() for mask in masks)] += 1
    return dict(counts)


def metrics(result):
    return {key: result[key] for key in (
        "space", "counts", "probabilities", "probability_fractions", "best_prize_counts",
        "winning_ticket_count_counts", "expected_winning_tickets", "expected_winning_tickets_fraction")}


class RuleAndValidationTests(unittest.TestCase):
    def test_parent_rule_manifest_consistency(self):
        path = SCRIPT.parents[1] / "references/rules_v2.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        rules = c.rules_info()
        for key in ("version", "effective_from_issue", "scope", "front", "back", "space",
                    "winning_tiers", "historical_unverified_rule_scope"):
            self.assertEqual(rules[key], manifest[key], key)
        for tier, conditions in manifest["winning_tiers"].items():
            for h, b in conditions:
                self.assertEqual(c.winning_tier(h, b), int(tier))

    def test_all_18_hit_states_and_13_winning_conditions(self):
        self.assertEqual(len(EXPECTED_TIERS), 13)
        self.assertEqual(len(c.rules_info()["winning_conditions"]), 13)
        self.assertEqual(c.rules_info()["effective_from_issue"], "26014")
        self.assertEqual(c.rules_info()["effective_from_draw_date"], "2026-02-02")
        for h, b in product(range(6), range(3)):
            expected = EXPECTED_TIERS.get((h, b), 0)
            for classify in (c.prize_level, c.winning_tier, c.prize_tier):
                self.assertEqual(classify(h, b), expected)
            self.assertEqual(bool(expected), h >= 3 or b == 2 or (h >= 2 and b >= 1))

    def test_invalid_hit_counts(self):
        for h, b in ((-1, 0), (6, 0), (0, -1), (0, 3), (True, 1), (2, False), (2.0, 1), (2, "1")):
            with self.subTest(h=h, b=b), self.assertRaises(ValueError):
                c.winning_tier(h, b)

    def test_normalization_is_non_mutating(self):
        ticket = {"front": [5, 2, 3, 1, 4], "back": (2, 1), "note": "ignored metadata"}
        before = deepcopy(ticket)
        self.assertEqual(c.validate_ticket(ticket), TICKET)
        self.assertEqual(ticket, before)
        self.assertEqual(c.validate_tickets([ticket]), [TICKET])

    def test_invalid_tickets_and_counts(self):
        invalid = [None, [], "1 2 3 4 5 + 1 2", {},
                   {"front": [1, 2, 3, 4, 4], "back": [1, 2]},
                   {"front": [0, 2, 3, 4, 5], "back": [1, 2]},
                   {"front": [1, 2, 3, 4, 36], "back": [1, 2]},
                   {"front": [True, 2, 3, 4, 5], "back": [1, 2]},
                   {"front": [1.0, 2, 3, 4, 5], "back": [1, 2]},
                   {"front": [1, 2, 3, 4, 5], "back": [1, 13]},
                   {"front": [1, 2, 3, 4, 5], "back": [1, 1]},
                   {"front": [1, 2, 3, 4], "back": [1, 2]},
                   {"front": "12345", "back": [1, 2]}]
        for ticket in invalid:
            with self.subTest(ticket=ticket), self.assertRaises(ValueError):
                c.validate_ticket(ticket)
        for tickets in ([], [TICKET] * 6, [TICKET] * 100, None, "tickets", iter([TICKET])):
            with self.subTest(tickets=str(tickets)), self.assertRaises(ValueError):
                c.evaluate_portfolio(tickets)

    def test_no_cross_ticket_any_prize_high_hit_or_jackpot(self):
        tickets = [TICKET, {"front": [6, 7, 8, 9, 10], "back": [3, 4]}]
        result = c.judge_portfolio(tickets, {"front": [1, 2, 11, 12, 13], "back": [3, 5]})
        self.assertEqual([(r["front_hits"], r["back_hits"]) for r in result["tickets"]], [(2, 0), (0, 1)])
        self.assertFalse(result["any_prize"])
        self.assertTrue(result["zero_prize"])
        self.assertEqual(result["best_prize"], 0)
        result = c.judge_portfolio(tickets, {"front": [1, 2, 3, 11, 12], "back": [3, 5]})
        self.assertTrue(result["any_prize"])
        self.assertFalse(result["high_hit"])
        result = c.judge_portfolio(tickets, {"front": [1, 2, 3, 4, 5], "back": [3, 4]})
        self.assertFalse(result["jackpot"])
        self.assertEqual(result["best_prize"], 3)
        self.assertEqual(result["winning_ticket_count"], 2)


class ExactCountingTests(unittest.TestCase):
    def test_small_space_12_of_15_and_14_of_15(self):
        for tickets, expected in (([(1, 2), (1, 3)], 12), ([(1, 2), (3, 4)], 14)):
            counts = c.zone_hit_vector_counts(tickets, 6, 2)
            self.assertEqual(counts, brute_zone(tickets, 6, 2))
            self.assertEqual(sum(counts.values()), 15)
            self.assertEqual(sum(n for hits, n in counts.items() if max(hits) >= 1), expected)

    def test_not_merely_pairwise_overlap(self):
        star, triangle = [(1, 2), (1, 3), (1, 4)], [(1, 2), (1, 3), (2, 3)]
        pairwise = lambda tickets: [len(set(a).intersection(b)) for a, b in combinations(tickets, 2)]
        self.assertEqual(pairwise(star), pairwise(triangle))
        a, b = (c.zone_hit_vector_counts(tickets, 6, 2) for tickets in (star, triangle))
        self.assertNotEqual(a, b)
        self.assertEqual(sum(n for h, n in a.items() if max(h)), 14)
        self.assertEqual(sum(n for h, n in b.items() if max(h)), 12)

    def test_all_small_two_ticket_structures(self):
        pairs = list(combinations(range(1, 7), 2))
        for a, b in product(pairs, repeat=2):
            self.assertEqual(c.zone_hit_vector_counts([a, b], 6, 2), brute_zone([a, b], 6, 2))

    def test_small_random_structures_and_zero_draws(self):
        rng = random.Random(3107)
        for count in range(1, 6):
            for _ in range(6):
                tickets = [tuple(rng.sample(range(1, 9), rng.randrange(1, 7))) for _ in range(count)]
                for draw_size in (0, 2, 5):
                    self.assertEqual(c.zone_hit_vector_counts(tickets, 8, draw_size),
                                     brute_zone(tickets, 8, draw_size))

    def test_real_front_and_back_full_enumeration_oracle(self):
        rng = random.Random(917)
        front = [rng.sample(range(1, 36), 5) for _ in range(5)]
        back = [rng.sample(range(1, 13), 2) for _ in range(5)]
        for tickets, population, draw_size, space in ((front, 35, 5, 324632), (back, 12, 2, 66)):
            exact = c.zone_hit_vector_counts(tickets, population, draw_size)
            self.assertEqual(exact, brute_zone(tickets, population, draw_size))
            self.assertEqual(sum(exact.values()), space)

    def test_small_joint_space_independent_oracle(self):
        fronts, backs = [(1, 2, 3), (3, 4, 5), (1, 5, 6)], [(1, 2), (2, 3), (3, 4)]
        fcounts, bcounts = c.zone_hit_vector_counts(fronts, 6, 3), c.zone_hit_vector_counts(backs, 4, 2)
        exact = c._combine_vectors(tuple(fcounts.items()), tuple(bcounts.items()), 3)
        best, winners, high = [0] * 8, [0] * 4, 0
        for f, b in product(combinations(range(1, 7), 3), combinations(range(1, 5), 2)):
            hits = [(len(set(t).intersection(f)), len(set(u).intersection(b))) for t, u in zip(fronts, backs)]
            levels = [EXPECTED_TIERS.get(pair, 0) for pair in hits]
            won = [level for level in levels if level]
            best[min(won, default=0)] += 1
            winners[len(won)] += 1
            high += any(h >= 3 and k >= 1 for h, k in hits)
        self.assertEqual(exact, (tuple(best), tuple(winners), high))
        self.assertEqual(sum(best), 120)

    def test_hypergeometric_formula_and_space(self):
        self.assertEqual(c.SPACE, comb(35, 5) * comb(12, 2))
        self.assertEqual(c.FRONT_SPACE * c.BACK_SPACE, c.SPACE)
        oracle = c.single_ticket_oracle()
        total_probability = Fraction(0)
        for h, b in product(range(6), range(3)):
            count = comb(5, h) * comb(30, 5 - h) * comb(2, b) * comb(10, 2 - b)
            self.assertEqual(oracle["joint_hit_counts"][h][b], count)
            total_probability += Fraction(count, c.SPACE)
        self.assertEqual(total_probability, 1)
        self.assertEqual(metrics(c.evaluate_portfolio([TICKET])), metrics(oracle))
        self.assertEqual(oracle["counts"]["any_prize"], c.SINGLE_ANY_PRIZE_COUNT)
        self.assertEqual(oracle["counts"]["high_hit"], c.SINGLE_HIGH_HIT_COUNT)
        self.assertEqual(oracle["counts"]["jackpot"], 1)

    def test_hypergeometric_impossible_states_and_validation(self):
        self.assertEqual(c.hypergeometric_hit_counts(6, 2, 5), (0, 2, 4, 0, 0, 0))
        self.assertEqual(c.hypergeometric_hit_counts(6, 0, 0), (1,))
        for args in ((0, 0, 0), (6, 7, 2), (6, 2, 7), (6, True, 2)):
            with self.assertRaises(ValueError):
                c.hypergeometric_hit_counts(*args)

    def test_zone_validation(self):
        invalid = [([], 6, 2), ([(1, 1)], 6, 2), ([(0, 1)], 6, 2), ([(1, True)], 6, 2),
                   ([(1, 2)] * 6, 6, 2), ([(1, 2)], 36, 2), ([(1, 2)], 6, 6)]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                c.zone_hit_vector_counts(*args)

    def test_conservation_prize_distributions_and_linear_expectation(self):
        for count in range(1, 6):
            for tickets in (BASELINE[:count], [TICKET] * count, c.proven_high_hit(93, count)["tickets"]):
                result = c.evaluate_portfolio(tickets)
                counts = result["counts"]
                self.assertEqual(counts["zero_prize"] + counts["any_prize"], c.SPACE)
                self.assertLessEqual(counts["high_hit"], counts["any_prize"])
                self.assertEqual(sum(result["best_prize_counts"].values()), c.SPACE)
                self.assertEqual(sum(result["winning_ticket_count_counts"].values()), c.SPACE)
                self.assertEqual(result["best_prize_counts"]["0"], counts["zero_prize"])
                self.assertEqual(result["best_prize_counts"]["1"], counts["jackpot"])
                self.assertEqual(counts["jackpot"], result["unique_ticket_count"])
                numerator = sum(int(k) * n for k, n in result["winning_ticket_count_counts"].items())
                self.assertEqual(numerator, count * c.SINGLE_ANY_PRIZE_COUNT)
                self.assertEqual(result["expected_winning_tickets_fraction"]["numerator"], numerator)
                self.assertEqual(result["expected_winning_tickets"], numerator / c.SPACE)

    def test_duplicate_tickets_are_not_independent(self):
        one = c.evaluate_portfolio([TICKET])
        five = c.evaluate_portfolio([TICKET] * 5)
        self.assertEqual(one["counts"], five["counts"])
        self.assertEqual(five["duplicate_ticket_count"], 4)
        self.assertEqual(five["winning_ticket_count_counts"]["5"], one["counts"]["any_prize"])
        self.assertEqual(sum(five["winning_ticket_count_counts"][str(i)] for i in range(1, 5)), 0)

    def test_relabeling_and_ticket_order_invariance(self):
        original = c.evaluate_portfolio(BASELINE)
        for seed in (0, 1, -7, 20260911):
            renamed = c.relabel_portfolio(BASELINE, seed)
            self.assertEqual(c.portfolio_signature(renamed), c.portfolio_signature(BASELINE))
            self.assertEqual(c.evaluate_portfolio(renamed), original)
            self.assertEqual(metrics(c.evaluate_portfolio(list(reversed(renamed)))), metrics(original))

    def test_relabeling_uses_same_map_for_linked_baselines(self):
        renamed = c.relabel_portfolio(BASELINE, 17)
        for original, changed in zip(BASELINE, renamed):
            self.assertEqual(c.relabel_portfolio([original], 17), [changed])
        self.assertEqual(BASELINE[0], TICKET)

    def test_relabeling_hits_structural_cache(self):
        c._coverage_counts.cache_clear()
        expected = c.evaluate_portfolio(BASELINE)
        before = c._coverage_counts.cache_info()
        for seed in range(10):
            self.assertEqual(c.evaluate_portfolio(c.relabel_portfolio(BASELINE, seed)), expected)
        after = c._coverage_counts.cache_info()
        self.assertEqual(after.misses, before.misses)
        self.assertEqual(after.hits - before.hits, 10)

    def test_result_mutations_do_not_poison_cache(self):
        expected = c.evaluate_portfolio(BASELINE)
        result = c.evaluate_portfolio(BASELINE)
        result["counts"]["any_prize"] = -1
        result["rules"]["winning_conditions"].clear()
        result["evidence"]["front_membership_cell_sizes"][0] = -1
        self.assertEqual(c.evaluate_portfolio(BASELINE), expected)
        zone = c.zone_hit_vector_counts([(1, 2)], 6, 2)
        zone.clear()
        self.assertEqual(sum(c.zone_hit_vector_counts([(1, 2)], 6, 2).values()), 15)

    def test_json_compatible_exact_results(self):
        for result in (c.evaluate_portfolio(BASELINE), c.single_ticket_oracle(), c.portfolio_signature(BASELINE)):
            self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)
        self.assertTrue(all(type(n) is int for n in c.evaluate_portfolio(BASELINE)["counts"].values()))


class ConstructionTests(unittest.TestCase):
    def test_22505_over_1020272_upper_bound_and_counts_1_to_5(self):
        for count in range(1, 6):
            result = c.proven_high_hit(20260911, count)
            fronts = [set(t["front"]) for t in result["tickets"]]
            self.assertTrue(all(a.isdisjoint(b) for a, b in combinations(fronts, 2)))
            self.assertEqual(result["evaluation"]["counts"]["high_hit"], count * 94521)
            bound = result["evidence"]["union_upper_bound_fraction"]
            self.assertEqual(Fraction(bound["numerator"], bound["denominator"]), Fraction(count * 94521, c.SPACE))
            self.assertEqual(result["status"], "HIGH_HIT_UPPER_BOUND_ATTAINED")
            self.assertEqual(result["evidence"]["any_prize_optimality"], "NOT_CLAIMED")
        self.assertEqual(bound, {"numerator": 22505, "denominator": 1020272})
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_construction_deterministic_and_does_not_mutate_global_rng(self):
        state = random.getstate()
        self.assertEqual(c.proven_high_hit(7), c.proven_high_hit(7))
        self.assertNotEqual(c.proven_high_hit(7)["tickets"], c.proven_high_hit(8)["tickets"])
        self.assertEqual(random.getstate(), state)

    def test_constructor_input_validation(self):
        for count in (0, 6, True, 1.0):
            with self.assertRaises(ValueError):
                c.proven_high_hit(0, count)
        for seed in (None, True, 1.0, "1"):
            with self.assertRaises(ValueError):
                c.proven_high_hit(seed)
            with self.assertRaises(ValueError):
                c.relabel_portfolio(BASELINE, seed)


class SearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(c, "evaluate_portfolio", wraps=c.evaluate_portfolio) as evaluate:
            cls.result = c.optimize_any_prize(20260911, BASELINE)
            cls.actual_calls = evaluate.call_count

    def test_budget_is_total_including_all_eight_starts_and_prefixes(self):
        result = self.result
        self.assertEqual(self.actual_calls, 128)
        self.assertEqual(result["budget"]["used"], self.actual_calls)
        self.assertEqual(result["budget"]["starts_run"], 8)
        self.assertEqual(result["budget"]["remaining"], 0)
        self.assertEqual(1 + sum(r["used"] for r in result["budget"]["per_start"]), 128)
        self.assertEqual(result["budget"]["full_portfolio_evaluations"] +
                         result["budget"]["partial_portfolio_evaluations"], 128)
        self.assertEqual([event["evaluation"] for event in result["trace"]], list(range(1, 129)))
        self.assertEqual(len(result["search"]["start_seeds"]), 8)

    def test_baseline_non_degradation_and_honest_evidence(self):
        result = self.result
        self.assertEqual(result["evaluation"], c.evaluate_portfolio(result["tickets"]))
        self.assertEqual(result["baseline_evaluation"], c.evaluate_portfolio(BASELINE))
        self.assertGreaterEqual(result["metric_delta_counts"]["any_prize"], 0)
        self.assertTrue(result["evidence"]["baseline_non_degradation_verified"])
        self.assertFalse(result["evidence"]["global_optimality_claimed"])
        self.assertFalse(result["evidence"]["local_optimality_proven"])
        self.assertFalse(result["evidence"]["all_metrics_improved_claimed"])
        self.assertEqual(result["evidence"]["optimality"], "NOT_PROVEN")

    def test_improvement_trajectory_is_exact_and_strict(self):
        previous = self.result["baseline_evaluation"]["counts"]["any_prize"]
        improvements = self.result["improvement_trace"]
        self.assertEqual(improvements[0]["phase"], "baseline")
        for event in improvements[1:]:
            self.assertGreater(event["any_prize_count"], previous)
            self.assertEqual(event["delta_count"], event["any_prize_count"] - previous)
            self.assertEqual(c.evaluate_portfolio(event["tickets"])["counts"]["any_prize"], event["any_prize_count"])
            previous = event["any_prize_count"]
        self.assertEqual(previous, self.result["evaluation"]["counts"]["any_prize"])

    def test_single_replacements_both_zones_only_accept_strict_gain(self):
        moves = [e for e in self.result["trace"] if e["phase"] == "single_number_replace"]
        self.assertEqual({e["move"]["zone"] for e in moves}, {"front", "back"})
        for event in moves:
            self.assertEqual(event["accepted"], event["any_prize_count"] > event["previous_any_prize_count"])
        changed = c._replace(BASELINE, 2, "front", 6, 35)
        self.assertEqual(changed[:2] + changed[3:], BASELINE[:2] + BASELINE[3:])
        self.assertEqual(changed[2]["back"], BASELINE[2]["back"])
        self.assertEqual(set(changed[2]["front"]) ^ set(BASELINE[2]["front"]), {6, 35})

    def test_greedy_selects_best_exact_shortlisted_prefix(self):
        groups = {}
        for event in self.result["trace"]:
            if event["phase"] == "greedy_candidate":
                groups.setdefault((event["start"], event["slot"]), []).append(event)
        self.assertTrue(groups)
        for events in groups.values():
            selected = [e for e in events if e["selected_for_prefix"]]
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["any_prize_count"], max(e["any_prize_count"] for e in events))

    def test_replay_identical_with_warm_or_cold_caches(self):
        c._zone_vectors.cache_clear()
        c._coverage_counts.cache_clear()
        self.assertEqual(c.optimize_any_prize(20260911, BASELINE), self.result)
        self.assertEqual(c.optimize_any_prize(20260911, BASELINE), self.result)
        self.assertEqual(json.loads(json.dumps(self.result, allow_nan=False)), self.result)

    def test_frozen_search_fixture(self):
        frozen_hash = "ec8f73fcbce366f6e97ab595595b8be6e5ab6dd4ce9038879a3e32a0e3b933df"
        actual = hashlib.sha256(json.dumps(self.result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(actual, frozen_hash)
        self.assertEqual(self.result["baseline_evaluation"]["counts"]["any_prize"], 6133166)
        self.assertEqual(self.result["evaluation"]["counts"]["any_prize"], 6915965)

    def test_counts_1_to_5_and_small_budgets(self):
        for count in range(1, 6):
            for budget in (1, 2, 8, 17):
                with patch.object(c, "evaluate_portfolio", wraps=c.evaluate_portfolio) as evaluate:
                    result = c.optimize_any_prize(19, BASELINE[:count], count, budget=budget)
                self.assertEqual(evaluate.call_count, result["budget"]["used"])
                self.assertLessEqual(evaluate.call_count, budget)
                self.assertGreaterEqual(result["metric_delta_counts"]["any_prize"], 0)
                self.assertEqual(len(result["tickets"]), count)
                if budget == 1 or count == 1:
                    self.assertEqual(result["tickets"], BASELINE[:count])
                    self.assertEqual(result["status"], "BASELINE_RETAINED")

    def test_invalid_protocol_parameters_and_baseline(self):
        invalid = [{"budget": 0}, {"budget": 129}, {"budget": True}, {"budget": 2.0},
                   {"starts": 0}, {"starts": 9}, {"starts": True}, {"count": 0}, {"count": 6}]
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                c.optimize_any_prize(0, BASELINE, **kwargs)
        with self.assertRaisesRegex(ValueError, "BASELINE_COUNT_MISMATCH"):
            c.optimize_any_prize(0, BASELINE[:3])
        with self.assertRaises(ValueError):
            c.optimize_any_prize("0", BASELINE)

    def test_search_does_not_mutate_input_or_global_rng(self):
        tickets, state = deepcopy(BASELINE), random.getstate()
        c.optimize_any_prize(18, tickets, budget=17)
        self.assertEqual(tickets, BASELINE)
        self.assertEqual(random.getstate(), state)

    def test_cross_process_hash_seed_replay(self):
        code = (f"import sys,json,hashlib; sys.path.insert(0,{str(SCRIPT.parent)!r}); "
                f"import dlt_coverage as c; r=c.optimize_any_prize(20260911,{BASELINE!r}); "
                "print(hashlib.sha256(json.dumps(r,sort_keys=True,separators=(',',':')).encode()).hexdigest())")
        outputs = [subprocess.check_output([sys.executable, "-B", "-c", code],
                                          env=dict(os.environ, PYTHONHASHSEED=seed), text=True).strip()
                   for seed in ("1", "987654")]
        expected = hashlib.sha256(json.dumps(self.result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(outputs, [expected, expected])


class IsolationTests(unittest.TestCase):
    def test_cache_bounds_and_public_exports(self):
        self.assertEqual(c._zone_vectors.cache_parameters()["maxsize"], 64)
        self.assertEqual(c._coverage_counts.cache_parameters()["maxsize"], 512)
        for name in c.__all__:
            self.assertTrue(hasattr(c, name), name)
        self.assertLessEqual(c._zone_vectors.cache_info().currsize, 64)
        self.assertLessEqual(c._coverage_counts.cache_info().currsize, 512)

    def test_import_and_calls_have_no_network_file_writes_or_global_rng_effects(self):
        code = f"""
import json, os, random, sys
sys.path.insert(0, {str(SCRIPT.parent)!r})
state = random.getstate()
def audit(event, args):
    if event == 'open':
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in 'wax+')) or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)):
            raise AssertionError('UNEXPECTED_FILE_WRITE')
    if event.startswith('socket.') or event in ('os.system', 'subprocess.Popen'):
        raise AssertionError('UNEXPECTED_EXTERNAL_EFFECT')
sys.addaudithook(audit)
import dlt_coverage as c
assert c._coverage_counts.cache_info().currsize == 0
assert c._zone_vectors.cache_info().currsize == 0
c.evaluate_portfolio({BASELINE!r})
c.proven_high_hit(0)
c.optimize_any_prize(0, {BASELINE!r}, budget=9)
c.relabel_portfolio({BASELINE!r}, 0)
assert random.getstate() == state
assert not any(name.startswith(('dlt.', 'sporttery', 'requests', 'numpy', 'keras', 'tensorflow')) for name in sys.modules)
print('OK')
"""
        output = subprocess.check_output([sys.executable, "-B", "-c", code], text=True)
        self.assertEqual(output, "OK\n")


if __name__ == "__main__":
    unittest.main()
