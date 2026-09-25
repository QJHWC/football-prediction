import math
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sporttery_probability as probability
import sporttery_local as local
import test_sporttery_local as fixtures


class ProbabilityContractTests(unittest.TestCase):
    def test_tail_and_all_markets_share_one_distribution(self):
        model = probability.poisson_distribution(6.6, 6.6, max_return_multiple=500000)
        self.assertLessEqual(model["tail_mass_bound"], 1e-10)
        self.assertLessEqual(model["ev_error_bound"], 1e-6)
        self.assertAlmostEqual(sum(map(sum, model["matrix"])), 1)
        plays = probability.derive_play_probabilities(model["matrix"], -1)
        for play in ("SPF", "RQSPF", "BF", "ZJQ", "BTTS"):
            self.assertAlmostEqual(sum(plays[play].values()), 1)
        draws = sum(v for k, v in plays["BF"].items()
                    if k == "平其它" or (":" in k and k.split(":")[0] == k.split(":")[1]))
        self.assertAlmostEqual(draws, plays["SPF"]["平"])

    def test_binomial_half_full_joint_preserves_full_time_marginal(self):
        matrix = probability.poisson_distribution(1.4, .9)["matrix"]
        joint = probability.half_full_distribution(matrix, .44)
        full = probability.derive_play_probabilities(matrix)["SPF"]
        for code, outcome in (("胜", "主胜"), ("平", "平"), ("负", "客胜")):
            self.assertAlmostEqual(sum(p for k, p in joint.items() if k[1] == code), full[outcome])
        self.assertGreater(joint["胜负"], 0)

    def test_audit_finds_actual_frozen_market_mismatch(self):
        root = Path(__file__).resolve().parents[3]
        review = local.load_json(root / "reports/local_sporttery/20260908_180551_700220_mentor/review.json")
        match = next(m for m in review["matches"] if m["match_id"] == "周二008")
        audit = probability.audit_market_rows(match["rows"])
        self.assertFalse(audit["coherent"])
        self.assertAlmostEqual(audit["max_residual"], .01670210500728403)

    def test_invalid_and_degenerate_matrices_rejected(self):
        for matrix in ([[float("nan")]], [[-1, 2], [0, 0]], [[.2]]):
            with self.assertRaises(ValueError):
                probability.derive_play_probabilities(matrix)

    def test_same_odds_devig_does_not_create_selection_edge(self):
        odds = [1.6, 3., 5.]
        total = sum(1 / o for o in odds)
        for p, sp in zip(local.devig([1 / o for o in odds]), odds):
            self.assertAlmostEqual(p * sp - 1, 1 / total - 1)

    def test_republished_quote_and_derived_values_do_not_gain_weight(self):
        a = fixtures.reference('poisson')
        b = dict(a, source='B', lambda_home=2.5, lineage='B')
        alias = dict(a, source='repost', source_url='https://repost.invalid', lineage='repost')
        child = dict(a, source='derived', parents=['A'], lambda_home=3)
        kwargs = dict(now=fixtures.NOW, kickoff=fixtures.NOW + timedelta(hours=5))
        first = probability.build_match_model([a, b], **kwargs)
        second = probability.build_match_model([a, b, alias, child], **kwargs)
        self.assertEqual(first['central'], second['central'])
        self.assertEqual(len(second['sources']), 2)
        self.assertEqual(second['independent_upstream_count'], 0)

    def test_stale_quote_cannot_hide_fresh_identical_quote(self):
        ref = fixtures.reference('poisson')
        stale = dict(ref, observed_at=(fixtures.NOW - timedelta(days=10)).isoformat())
        result = probability.build_match_model([stale, ref], fixtures.NOW,
                                                fixtures.NOW + timedelta(hours=5))
        self.assertEqual(result['status'], 'shadow')
        self.assertEqual(len(result['sources']), 1)

    def test_equal_numeric_quotes_from_verified_groups_are_order_invariant(self):
        import itertools
        base = fixtures.reference('poisson')
        refs = [dict(base, source=name, lambda_home=rate, upstream_verified=True, upstream_id=group)
                for name, rate, group in [('A', 2., 'g1'), ('B', 2., 'g2'), ('C', .5, 'g1'), ('D', 1., 'g2')]]
        expected = None
        for order in itertools.permutations(refs):
            result = probability.build_match_model(order, fixtures.NOW, fixtures.NOW + timedelta(hours=5))
            if expected is None:
                expected = result['central']
            self.assertEqual(result['central'], expected)

    def test_spf_only_does_not_suppress_complete_same_artifact(self):
        simple = dict(fixtures.reference(), content_sha256='a' * 64)
        full = dict(fixtures.reference('poisson'), content_sha256='a' * 64)
        a = probability.build_match_model([simple, full], fixtures.NOW, fixtures.NOW + timedelta(hours=5))
        b = probability.build_match_model([full, simple], fixtures.NOW, fixtures.NOW + timedelta(hours=5))
        self.assertEqual(a, b)
        self.assertEqual(a['status'], 'shadow')


if __name__ == "__main__":
    unittest.main()
