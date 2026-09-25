"""Synthetic fixtures only: no empirical model training or financial evidence."""

import copy
import itertools
import json
import math
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import sporttery_team_model as team
from sporttery_validation import ValidationError, fingerprint
sys.path.pop(0)

CUTOFF = "2026-01-01T00:00:00Z"
FITTED = "2026-01-01T01:00:00Z"
AS_OF = "2026-01-02T00:00:00Z"


def protocol():
    return {"id": "synthetic-team-protocol", "registered_at": "2024-01-01T00:00:00Z",
            "scope": "regulation_90", "competition": "synthetic-league",
            "hyperparameters": {"half_life_days": 1000, "l2": 0.01, "learning_rate": 0.3,
                                "max_iterations": 2000, "tolerance": 1e-6, "min_matches_per_team": 3}}


def synthetic_matches(rounds=10):
    rng = random.Random(61)
    teams = ["A", "B", "C", "D"]
    attack = dict(zip(teams, [0.4, 0.15, -0.15, -0.4]))
    defence = dict(zip(teams, [0.3, 0.1, -0.1, -0.3]))
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)

    def poisson(lam):
        count, product, stop = 0, 1.0, math.exp(-lam)
        while product > stop:
            product *= rng.random()
            count += 1
        return count - 1

    rows = []
    for h, a in list(itertools.permutations(teams, 2)) * rounds:
        kickoff = start + timedelta(days=len(rows))
        neutral = len(rows) % 5 == 0
        goals_h = poisson(math.exp(0.25 + (0 if neutral else 0.25) + attack[h] - defence[a]))
        goals_a = poisson(math.exp(0.25 + attack[a] - defence[h]))
        row = {"match_id": f"synthetic-{len(rows)}", "home": h, "away": a,
               "goals_home": goals_h, "goals_away": goals_a, "kickoff_at": kickoff.isoformat(),
               "finished_at": (kickoff + timedelta(hours=2)).isoformat(),
               "known_at": (kickoff + timedelta(hours=3)).isoformat(),
               "first_seen_at": (kickoff + timedelta(hours=4)).isoformat(),
               "status": "final", "scope": "regulation_90", "competition": "synthetic-league", "neutral": neutral}
        row["sha256"] = fingerprint(row)
        rows.append(row)
    return rows


class TeamModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.matches = synthetic_matches()
        cls.artifact = team.fit_team_model(cls.matches, protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)

    def test_fit_converges_identifiably_and_stays_shadow(self):
        value = self.artifact
        self.assertEqual(value["status"], "fitted")
        self.assertEqual(value["design_rank"], value["design_parameters"])
        self.assertEqual(value["mode"], "shadow")
        self.assertFalse(value["eligible_for_purchase"])
        self.assertEqual(value["validation_status"], "not_empirically_validated")
        for name in ("attack", "defence"):
            self.assertAlmostEqual(sum(value["parameters"][name].values()), 0, places=12)
        self.assertLess(value["optimization"]["final_objective"], value["optimization"]["initial_objective"])

    def test_informative_synthetic_attack_order_is_recovered(self):
        params = self.artifact["parameters"]
        self.assertGreater(params["attack"]["A"], params["attack"]["D"])
        self.assertGreater(params["home_advantage"], 0)

    def test_fit_order_determinism_and_input_immutability(self):
        matches = copy.deepcopy(self.matches)
        before = fingerprint(matches)
        value = team.fit_team_model(list(reversed(matches)), protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)
        self.assertEqual(value, self.artifact)
        self.assertEqual(fingerprint(matches), before)

    def test_artifact_contains_scope_protocol_data_and_cutoff_receipts(self):
        value = self.artifact
        for key in ("data_sha256", "protocol_sha256", "artifact_sha256"):
            self.assertEqual(len(value[key]), 64)
        self.assertEqual(value["training_cutoff"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(value["competition"], "synthetic-league")
        json.dumps(value, allow_nan=False)

    def test_coherent_prediction_and_tail_bound(self):
        value = team.predict_match(self.artifact, "A", "D", as_of=AS_OF)
        self.assertEqual(value["status"], "predicted")
        matrix = value["score_matrix"]
        self.assertAlmostEqual(sum(map(sum, matrix)), 1, places=12)
        self.assertAlmostEqual(sum(value["probabilities_1x2"].values()), 1, places=12)
        self.assertAlmostEqual(sum(value["total_goals"].values()), 1, places=12)
        self.assertLess(value["truncated_mass_bound"], 1e-10)
        self.assertAlmostEqual(sum(p for h, row in enumerate(matrix) for a, p in enumerate(row) if h > a),
                               value["probabilities_1x2"]["home"], places=12)
        self.assertAlmostEqual(value["btts_yes"], (1 - math.exp(-value["lambda_home"])) *
                               (1 - math.exp(-value["lambda_away"])), places=11)
        self.assertFalse(value["eligible_for_purchase"])
        json.dumps(value, allow_nan=False)

    def test_neutral_flag_removes_home_advantage_without_changing_away_lambda(self):
        home = team.predict_match(self.artifact, "A", "D", as_of=AS_OF)
        neutral = team.predict_match(self.artifact, "A", "D", as_of=AS_OF, neutral=True)
        self.assertAlmostEqual(home["lambda_home"] / neutral["lambda_home"],
                               math.exp(self.artifact["parameters"]["home_advantage"]))
        self.assertEqual(home["lambda_away"], neutral["lambda_away"])

    def test_cold_start_and_out_of_scope_have_no_probability_fallback(self):
        for kwargs in ({"home": "Unknown", "away": "A"}, {"home": "A", "away": "D", "competition": "another"}):
            value = team.predict_match(self.artifact, as_of=AS_OF, **kwargs)
            self.assertEqual(value["status"], "unsupported")
            self.assertNotIn("lambda_home", value)

    def test_as_of_before_fit_or_naive_is_rejected(self):
        for as_of in (CUTOFF, "2026-01-02T00:00:00"):
            with self.assertRaises(ValidationError):
                team.predict_match(self.artifact, "A", "D", as_of=as_of)

    def test_hash_tampering_rejected(self):
        value = copy.deepcopy(self.artifact)
        value["parameters"]["attack"]["A"] += 0.01
        with self.assertRaisesRegex(ValidationError, "HASH_MISMATCH"):
            team.predict_match(value, "A", "D", as_of=AS_OF)

    def test_rehashed_artifact_still_requires_identifiability_and_protocol_consistency(self):
        for change in (lambda a: a["parameters"]["attack"].update(A=99),
                       lambda a: a.update(protocol_sha256="b" * 64)):
            value = copy.deepcopy(self.artifact)
            change(value)
            value["artifact_sha256"] = fingerprint({k: v for k, v in value.items() if k != "artifact_sha256"})
            with self.assertRaises(ValidationError):
                team.predict_match(value, "A", "D", as_of=AS_OF)

    def test_time_weights_are_explicit_protocol_changes(self):
        p = protocol()
        p["hyperparameters"]["half_life_days"] = 30
        value = team.fit_team_model(self.matches, p, train_cutoff=CUTOFF, fitted_at=FITTED)
        self.assertEqual(value["status"], "fitted")
        self.assertNotEqual(value["parameters"], self.artifact["parameters"])
        self.assertNotEqual(value["protocol_sha256"], self.artifact["protocol_sha256"])

    def test_artifact_does_not_alias_mutable_protocol_input(self):
        p = protocol()
        value = team.fit_team_model(self.matches, p, train_cutoff=CUTOFF, fitted_at=FITTED)
        p["hyperparameters"]["l2"] = 99
        self.assertEqual(team.predict_match(value, "A", "D", as_of=AS_OF)["status"], "predicted")

    def test_future_known_or_backfilled_training_labels_rejected(self):
        for key in ("known_at", "first_seen_at"):
            rows = copy.deepcopy(self.matches)
            rows[0][key] = "2026-01-02T00:00:00Z"
            with self.assertRaisesRegex(ValidationError, "NOT_AVAILABLE_AT_CUTOFF"):
                team.fit_team_model(rows, protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)

    def test_sp_and_odds_columns_are_rejected_not_used(self):
        for field in ("SP", "sp", "odds", "sporttery_sp", "lambda_from_odds"):
            rows = copy.deepcopy(self.matches)
            rows[0][field] = 2.0
            with self.assertRaisesRegex(ValidationError, "NO_SP_OR_ODDS"):
                team.fit_team_model(rows, protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)

    def test_inplay_extra_time_and_invalid_goals_rejected(self):
        for field, value in (("status", "inplay"), ("scope", "including_extra_time"), ("goals_home", 1.5),
                             ("neutral", 0), ("competition", "another")):
            rows = copy.deepcopy(self.matches)
            rows[0][field] = value
            with self.assertRaises(ValidationError):
                team.fit_team_model(rows, protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)

    def test_explicit_registered_hyperparameters_required(self):
        p = protocol()
        del p["hyperparameters"]["half_life_days"]
        with self.assertRaises(ValidationError):
            team.fit_team_model(self.matches, p, train_cutoff=CUTOFF, fitted_at=FITTED)
        p = protocol()
        p["registered_at"] = "2026-01-02T00:00:00Z"
        with self.assertRaisesRegex(ValidationError, "TIME_LEAKAGE"):
            team.fit_team_model(self.matches, p, train_cutoff=CUTOFF, fitted_at=FITTED)

    def test_duplicate_training_games_rejected(self):
        with self.assertRaisesRegex(ValidationError, "DUPLICATE_MATCH"):
            team.fit_team_model(self.matches + [self.matches[0]], protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)

    def test_sparse_and_unidentifiable_designs_not_fitted(self):
        sparse = team.fit_team_model(self.matches[:1], protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)
        self.assertEqual(sparse["status"], "unsupported")
        rows = copy.deepcopy(self.matches)
        for row in rows:
            row["neutral"] = True
        value = team.fit_team_model(rows, protocol(), train_cutoff=CUTOFF, fitted_at=FITTED)
        self.assertEqual(value["reasons"], ["UNIDENTIFIABLE_DESIGN"])
        self.assertIsNone(value["parameters"])

    def test_no_convergence_does_not_publish_partial_parameters(self):
        p = protocol()
        p["hyperparameters"]["max_iterations"] = 1
        value = team.fit_team_model(self.matches, p, train_cutoff=CUTOFF, fitted_at=FITTED)
        self.assertEqual(value["status"], "not_converged")
        self.assertIsNone(value["parameters"])
        self.assertEqual(team.predict_match(value, "A", "D", as_of=AS_OF)["reason"], "MODEL_NOT_FITTED")


if __name__ == "__main__":
    unittest.main()
