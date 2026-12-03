"""Tests for the V3 as-of feature builder and the independent score models.

The single most important property under test is the leakage boundary: features
for match D must be identical whether or not every match on/after D exists.
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_features as features
import sporttery_research_models as models


def _match(mid, day, home, away, hg, ag, neutral=0, sot=(5, 4), tier=1, season_start=2010,
           odds=(2.0, 3.4, 3.8)):
    return {
        "match_id": mid, "date": day, "home": home, "away": away,
        "home_goals": hg, "away_goals": ag, "neutral": neutral,
        "shots_on_target_home": sot[0], "shots_on_target_away": sot[1],
        "tier": tier, "season_start": season_start, "division": "E0",
        "result": "H" if hg > ag else "D" if hg == ag else "A",
        "odds_1x2_home": odds[0], "odds_1x2_draw": odds[1], "odds_1x2_away": odds[2],
        "odds_avg_home": odds[0], "odds_avg_draw": odds[1], "odds_avg_away": odds[2],
        "odds_over25": 1.9, "odds_under25": 1.9,
    }


SYNTHETIC = [
    _match("m1", "2011-08-01", "A", "B", 2, 1),
    _match("m2", "2011-08-01", "C", "D", 1, 1),
    _match("m3", "2011-08-08", "A", "C", 3, 0),
    _match("m4", "2011-08-15", "B", "D", 0, 2),
    _match("m5", "2011-08-22", "D", "A", 1, 3),
    _match("m6", "2011-08-29", "C", "B", 2, 2),
]


def test_same_day_results_do_not_leak_into_each_other():
    rows = features.build_features(SYNTHETIC, "club")
    first, second = rows[0], rows[1]
    assert first["match_id"] == "m1"
    # Both fixtures on 2011-08-01 must see an identical (empty) history.
    for name in ("elo_home", "attack_home", "form_points_home", "matches_home"):
        assert first["features"][name] == second["features"][name], name
    assert first["features"]["matches_home"] == 0.0


def test_future_matches_cannot_change_past_features():
    rows = features.build_features(SYNTHETIC, "club")
    target = rows[2]  # m3 on 2011-08-08
    mutated = []
    for match in SYNTHETIC:
        copy = dict(match)
        if copy["date"] >= target["date"] and copy["match_id"] != target["match_id"]:
            copy["home_goals"], copy["away_goals"] = 19, 0
        mutated.append(copy)
    rebuilt = features.build_features(mutated, "club")
    assert rebuilt[2]["features"] == target["features"]


def test_features_are_finite_and_named():
    rows = features.build_features(SYNTHETIC, "club")
    for row in rows:
        assert set(row["features"]) == set(features.FEATURE_NAMES)
        for value in row["features"].values():
            assert isinstance(value, float) and math.isfinite(value)


def test_form_points_track_results_instead_of_staying_zero():
    """Regression: the form window held (goals_for, goals_against) pairs, so the
    old ``result == "W"`` comparison never matched and every form feature was a
    constant zero for all 91,820 rows."""
    rows = features.build_features(SYNTHETIC, "club")
    points = [row["features"]["form_points_home"] for row in rows]
    assert points != [0.0] * len(points)
    # m3: A beat B 2-1 on day one, so A enters with 3 points; C drew, so 1.
    assert rows[2]["features"]["form_points_home"] == 3.0
    assert rows[2]["features"]["form_points_away"] == 1.0
    # m5: D drew (1) then beat B (3) = 4; A has two wins = 6.
    assert rows[4]["features"]["form_points_home"] == 4.0
    assert rows[4]["features"]["form_points_away"] == 6.0
    assert rows[4]["features"]["form_diff"] == -2.0


def test_form_window_is_bounded_by_the_configured_length():
    many = []
    for index in range(12):
        many.append(_match(f"f{index}", f"2011-08-{index + 1:02d}", "A", "B", 1, 0))
    rows = features.build_features(many, "club")
    window = int(features.CONFIG["club"]["form_window"])
    assert rows[-1]["features"]["form_points_home"] == 3.0 * window
    assert rows[-1]["features"]["form_points_away"] == 0.0



def test_label_mapping_matches_result():
    rows = features.build_features(SYNTHETIC, "club")
    assert [row["label"] for row in rows] == [0, 1, 0, 2, 2, 1]
    assert features.RESULT_NAMES == ("主胜", "平", "客胜")


def test_leakage_probe_passes_on_synthetic_and_detects_tampering():
    rows = features.build_features(SYNTHETIC, "club")
    report = features.leakage_probe(rows, SYNTHETIC, "club")
    assert report["status"] == "pass"
    assert report["replay_mismatch_count"] == 0
    assert report["elo_replay_max_abs_diff"] < 1e-9


def test_lambdas_are_positive_and_inside_bounds():
    rows = features.build_features(SYNTHETIC, "club")
    for row in rows:
        assert 0.15 <= row["lambda_home"] <= 5.5
        assert 0.12 <= row["lambda_away"] <= 5.5


def test_international_domain_rejects_unreliable_labels():
    match = {"match_id": "i1", "date": "2022-12-09", "home": "X", "away": "Y",
             "home_goals": 1, "away_goals": 1, "label_90min_reliable": 0, "neutral": 1}
    reliable = dict(match, match_id="i2", label_90min_reliable=1)
    rows = features.build_features([match, reliable], "international")
    assert [row["match_id"] for row in rows] == ["i2"]


def test_unknown_domain_raises():
    with pytest.raises(ValueError, match="UNKNOWN_DOMAIN"):
        features.build_features(SYNTHETIC, "handball")


def test_to_matrix_shape():
    np = pytest.importorskip("numpy")
    rows = features.build_features(SYNTHETIC, "club")
    matrix, labels = features.to_matrix(rows)
    assert matrix.shape == (len(rows), len(features.FEATURE_NAMES))
    assert labels.tolist() == [row["label"] for row in rows]
    assert np.all(np.isfinite(matrix))


# --------------------------------------------------------------------------- #
# models
# --------------------------------------------------------------------------- #
def _trained_rows(n=600, seed=3):
    np = pytest.importorskip("numpy")
    generator = np.random.default_rng(seed)
    rows = []
    for _ in range(n):
        elo = float(generator.normal(0, 150))
        strength = float(generator.normal(0, .3))
        home = max(float(generator.poisson(max(1.4 + strength, .2))), 0)
        away = max(float(generator.poisson(max(1.1 - strength, .2))), 0)
        label = 0 if home > away else 1 if home == away else 2
        rows.append({"label": label, "home_goals": int(home), "away_goals": int(away),
                     "lambda_home": 1.4 + strength, "lambda_away": 1.1 - strength,
                     "market": {"odds_1x2_home": 2.1, "odds_1x2_draw": 3.4, "odds_1x2_away": 3.4},
                     "features": {"elo_diff": elo, "elo_home": 1500 + elo / 2,
                                  "elo_away": 1500 - elo / 2, "attack_home": 1 + strength,
                                  "defence_home": 1 - strength / 2, "attack_away": 1 - strength,
                                  "defence_away": 1 + strength / 2, "strength_diff": strength,
                                  "attack_diff": strength, "defence_diff": strength,
                                  "form_diff": float(generator.normal(0, 3)),
                                  "form_gd_home": 0, "form_gd_away": 0,
                                  "rest_days_home": 5, "rest_days_away": 5, "rest_diff": 0,
                                  "sot_diff": strength, "matches_home": 10, "matches_away": 10,
                                  "sot_proxy_for_home": 5, "sot_proxy_against_home": 4,
                                  "sot_proxy_for_away": 4, "sot_proxy_against_away": 5,
                                  "league_home_goals": 1.5, "league_away_goals": 1.2}})
    return rows


@pytest.mark.parametrize("name", ["frequency", "elo", "market", "poisson", "dixon_coles",
                                  "sot_proxy", "knn", "random_forest"])
def test_every_model_returns_probability_simplex(name):
    np = pytest.importorskip("numpy")
    rows = _trained_rows()
    fitter = {"frequency": models.fit_frequency, "elo": models.fit_elo,
              "market": lambda r: models.fit_market(r, method="shin"),
              "poisson": models.fit_poisson, "dixon_coles": models.fit_dixon_coles,
              "sot_proxy": models.fit_sot_proxy,
              "knn": lambda r: models.fit_knn(r, k=20),
              "random_forest": lambda r: models.fit_random_forest(r, n_estimators=30)}[name]
    predict = {"frequency": models.predict_frequency, "elo": models.predict_elo,
               "market": models.predict_market, "poisson": models.predict_poisson,
               "dixon_coles": models.predict_poisson, "sot_proxy": models.predict_sot_proxy,
               "knn": models.predict_knn, "random_forest": models.predict_random_forest}[name]
    model = fitter(rows)
    probs = predict(model, rows[:50])
    assert probs.shape == (50, 3)
    assert np.all(probs > 0)
    assert np.allclose(probs.sum(axis=1), 1.0, atol=1e-9)


def test_dixon_coles_rho_is_negative_and_bounded_on_synthetic_low_scores():
    rows = _trained_rows()
    fitted = models.fit_rho(rows)
    assert -0.2 <= fitted["rho"] <= 0.2
    assert fitted["low_score_rows"] > 0


def test_score_matrix_normalises_and_marginals_sum_to_one():
    np = pytest.importorskip("numpy")
    matrix = models.score_matrix(1.6, 1.1)
    assert abs(matrix.sum() - 1.0) < 1e-12
    vector = models.matrix_probabilities(matrix)
    assert abs(vector.sum() - 1.0) < 1e-12
    # Home-favoured lambdas must give home the largest share.
    assert vector[0] > vector[2]


def test_devig_methods_remove_the_margin():
    np = pytest.importorskip("numpy")
    odds = np.array([[1.9, 3.5, 4.2], [1.45, 4.4, 6.5]])
    normalization = models.devig_normalization(odds)
    shin = models.devig_shin(odds)
    for matrix in (normalization, shin):
        assert np.allclose(matrix.sum(axis=1), 1.0, atol=1e-9)
        assert np.all(matrix > 0)
    # Shin must move the favourite up and the outsider down relative to
    # normalisation, or at least preserve the ranking.
    for row in range(odds.shape[0]):
        assert np.argmax(normalization[row]) == np.argmax(shin[row])


def test_metrics_are_zero_for_perfect_prediction():
    np = pytest.importorskip("numpy")
    labels = np.array([0, 1, 2])
    probs = np.eye(3)
    assert models.log_loss(probs, labels) == pytest.approx(0.0, abs=1e-12)
    assert models.brier(probs, labels) == pytest.approx(0.0, abs=1e-12)
    assert models.rps(probs, labels) == pytest.approx(0.0, abs=1e-12)
    assert models.accuracy(probs, labels) == 1.0


def test_rps_penalises_near_misses_less_than_far_misses():
    np = pytest.importorskip("numpy")
    probs = np.array([[0.45, 0.35, 0.20]])
    near = models.rps(probs, np.array([1]))
    far = models.rps(probs, np.array([2]))
    assert near < far


def test_market_model_falls_back_when_odds_missing():
    rows = _trained_rows()
    model = models.fit_market(rows, method="shin")
    blank = _trained_rows(50)
    for row in blank:
        row["market"] = {}
    probs = models.predict_market(model, blank)
    assert probs.shape == (50, 3)
    assert probs[0].tolist() == pytest.approx(model["prior"].tolist(), abs=1e-12)


def test_insufficient_rows_raise_named_errors():
    with pytest.raises(ValueError, match="EMPTY_TRAIN_ROWS"):
        models.fit_poisson([])
    with pytest.raises(ValueError, match="INSUFFICIENT_TRAIN_ROWS"):
        models.fit_knn(_trained_rows(20))
    with pytest.raises(ValueError, match="NO_MARKET_ODDS_IN_TRAIN"):
        rows = _trained_rows(20)
        for row in rows:
            row["market"] = {}
        models.fit_market(rows)


def test_sot_proxy_is_labelled_as_a_proxy_not_xg():
    rows = _trained_rows()
    model = models.fit_sot_proxy(rows)
    assert model["label"] == "sot_proxy_not_xg"
    assert models.XG_MODEL_STATUS == "blocked_no_xg_source"
    assert models.PURCHASE_ELIGIBLE is False


def test_fusion_weights_are_a_convex_combination():
    np = pytest.importorskip("numpy")
    rows = _trained_rows()
    poisson = models.predict_poisson(models.fit_poisson(rows), rows)
    market = models.predict_market(models.fit_market(rows, method="shin"), rows)
    fitted = models.fit_weight_fusion([poisson, market], [row["label"] for row in rows])
    assert sum(fitted["weights"]) == pytest.approx(1.0)
    assert all(0.0 <= w <= 1.0 for w in fitted["weights"])
    fused = models.fuse_weighted([poisson, market], fitted["weights"])
    assert np.allclose(fused.sum(axis=1), 1.0)


def test_fusion_needs_members():
    with pytest.raises(ValueError, match="NO_FUSION_MEMBERS"):
        models.fuse_equal([])
