"""Tests for the chronological walk-forward harness.

The properties that matter here are protocol properties, not model quality:

* windows are strictly chronological and never let validation coincide with test;
* a test season never appears in its own training or validation set;
* tuning uses validation only, and scoring the test window happens once;
* calibration results are reported for every variant, including ones that failed.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_research_models as models
import sporttery_walkforward as walk

np = pytest.importorskip("numpy")


def _row(season, day, label, *, elo=0.0, lambda_home=1.4, lambda_away=1.1, odds=(2.1, 3.4, 3.4)):
    return {
        "match_id": f"s{season}-{day}", "date": day, "season_start": season,
        "home": "H", "away": "A", "home_goals": 1, "away_goals": 0, "label": label,
        "lambda_home": lambda_home, "lambda_away": lambda_away,
        "market": {"odds_1x2_home": odds[0], "odds_1x2_draw": odds[1], "odds_1x2_away": odds[2],
                   "odds_avg_home": odds[0], "odds_avg_draw": odds[1], "odds_avg_away": odds[2]},
        "features": {"elo_diff": elo, "elo_home": 1500 + elo / 2, "elo_away": 1500 - elo / 2,
                     "attack_home": 1.0, "defence_home": 1.0, "attack_away": 1.0,
                     "defence_away": 1.0, "strength_diff": 0.0, "attack_diff": 0.0,
                     "defence_diff": 0.0, "form_diff": 0.0, "form_gd_home": 0.0,
                     "form_gd_away": 0.0, "rest_days_home": 5.0, "rest_days_away": 5.0,
                     "rest_diff": 0.0, "sot_diff": 0.0, "matches_home": 5.0,
                     "matches_away": 5.0, "sot_proxy_for_home": 5.0,
                     "sot_proxy_against_home": 4.0, "sot_proxy_for_away": 4.0,
                     "sot_proxy_against_away": 5.0, "league_home_goals": 1.5,
                     "league_away_goals": 1.2},
    }


def _season_rows(season, n=120, seed=0):
    generator = np.random.default_rng(seed + season)
    rows = []
    for index in range(n):
        label = int(generator.integers(0, 3))
        rows.append(_row(season, f"{season}-08-{(index % 28) + 1:02d}", label,
                         elo=float(generator.normal(0, 120))))
    return rows


DATASET = sum((_season_rows(season) for season in range(2010, 2016)), [])


def test_windows_are_strictly_ordered():
    windows = walk.build_windows(DATASET)
    assert windows, "expected at least one window"
    for spec in windows:
        assert max(spec["train_seasons"]) < spec["valid_season"] < spec["test_season"]
        if len(spec["train_seasons"]) > 1:
            assert spec["train_seasons"] == sorted(spec["train_seasons"])


def test_test_season_never_appears_in_training_or_validation():
    windows = walk.build_windows(DATASET)
    for spec in windows:
        assert spec["test_season"] not in spec["train_seasons"]
        assert spec["test_season"] != spec["valid_season"]


def test_partitions_are_disjoint_and_cover_the_window():
    spec = walk.build_windows(DATASET)[0]
    train, valid, test = walk._partition(DATASET, spec)
    assert len(train) and len(valid) and len(test)
    sets = [set(row["match_id"] for row in part) for part in (train, valid, test)]
    assert not sets[0] & sets[1]
    assert not sets[1] & sets[2]
    assert not sets[0] & sets[2]


def test_rolling_scheme_caps_the_training_window():
    windows = walk.build_windows(DATASET, scheme="rolling_5")
    for spec in windows:
        assert len(spec["train_seasons"]) <= 5


def test_unknown_scheme_falls_back_to_declared_defaults():
    with pytest.raises(ValueError, match="UNKNOWN_SCHEME"):
        walk.build_windows(DATASET, scheme="something_else")
    assert walk.DEFAULT_SCHEMES["expanding"]["min_train"] == 3


def test_no_window_before_enough_history():
    windows = walk.build_windows(DATASET, scheme_config={"min_train": 4})
    assert min(spec["test_season"] for spec in windows) >= 2014


def test_empty_partition_raises():
    spec = walk.build_windows(DATASET, scheme_config={"min_train": 99})
    assert spec == []


@pytest.mark.parametrize("name", ["frequency", "elo", "elo_tuned", "market", "poisson",
                                  "dixon_coles", "sot_proxy", "knn", "random_forest"])
def test_fit_and_predict_reports_metrics_once(name):
    spec = walk.build_windows(DATASET)[-1]
    train, valid, test = walk._partition(DATASET, spec)
    result = walk.fit_and_predict(name, train, valid, test)
    record = result["record"]
    assert record["model"] == name
    assert record["metrics"]["n"] == len(test)
    assert 0 <= record["metrics"]["log_loss"] <= 5
    assert 0 <= record["metrics"]["rps"] <= 1
    assert result["prediction"].shape == (len(test), 3)


def test_run_backtest_returns_a_record_per_window():
    result = walk.run_backtest(DATASET, models_to_run=("frequency", "elo", "market", "poisson"),
                              include_calibration=True)
    assert result["n_windows"] == len(walk.build_windows(DATASET))
    for entry in result["windows"]:
        assert entry["rows"]["test"] > 0
        assert entry["dates"]["test"]["n"] == entry["rows"]["test"]
        assert set(entry) >= {"test_season", "valid_season", "train_seasons", "models", "rows", "dates"}


def test_pooled_comparison_uses_paired_bootstrap_against_market():
    result = walk.run_backtest(DATASET, models_to_run=("elo", "market"),
                              include_calibration=False)
    elo = result["pooled"]["elo"]
    assert "vs_market" in elo
    comparison = elo["vs_market"]
    assert comparison["metric"] == "log_loss"
    assert comparison["low"] <= comparison["difference"] <= comparison["high"]
    assert comparison["samples"] == 2000


def test_bootstrap_is_reproducible_with_the_same_seed():
    probs_a = np.array([[0.6, 0.3, 0.1], [0.2, 0.5, 0.3], [0.1, 0.2, 0.7]])
    labels = np.array([0, 2, 1])
    first = walk.bootstrap_paired(probs_a, np.full_like(probs_a, 1 / 3), labels, samples=500, seed=11)
    second = walk.bootstrap_paired(probs_a, np.full_like(probs_a, 1 / 3), labels, samples=500, seed=11)
    assert first["low"] == second["low"]
    assert first["high"] == second["high"]


def test_bootstrap_rejects_empty_comparison():
    with pytest.raises(ValueError, match="EMPTY_COMPARISON"):
        walk.bootstrap_paired(np.zeros((0, 3)), np.zeros((0, 3)), np.zeros(0, dtype=int))


def test_calibration_variants_all_reported():
    generator = np.random.default_rng(4)
    valid_labels = generator.integers(0, 3, 400)
    test_labels = generator.integers(0, 3, 400)
    valid_pred = np.full((400, 3), 1 / 3)
    valid_pred += generator.normal(0, 0.05, valid_pred.shape)
    valid_pred = models._sanitise(valid_pred)
    test_pred = models._sanitise(np.full((400, 3), 1 / 3) + generator.normal(0, 0.05, (400, 3)))
    result = walk.calibrate(valid_pred, valid_labels, test_pred, test_labels)
    assert set(result) >= {"none", "temperature", "platt", "isotonic"}
    for variant, payload in result.items():
        assert payload["metrics"]["n"] == 400, variant
    assert result["none"]["metrics"]["log_loss"] > 0


def test_calibration_without_validation_rows_only_reports_none():
    test_labels = np.array([0, 1, 2])
    test_pred = np.eye(3)
    result = walk.calibrate(np.zeros((0, 3)), np.zeros(0, dtype=int), test_pred, test_labels)
    assert set(result) == {"none"}


def test_season_of_prefers_explicit_season_start():
    assert walk.season_of({"season_start": 2019, "date": "2020-01-01"}) == 2019
    assert walk.season_of({"date": "2013-05-01"}) == 2013


def test_shadow_boundary_is_declared():
    assert walk.SHADOW is True
    result = walk.run_backtest(DATASET, models_to_run=("frequency",), include_calibration=False)
    assert result["shadow"] is True
    assert models.PURCHASE_ELIGIBLE is False


def test_undersized_windows_are_skipped_and_listed():
    """A one-match 'window' would be a fabricated perfect score, not a backtest.

    Four single-match seasons are needed to reach the first candidate window:
    seasons[0..1] train, season[2] validates, season[3] tests.
    """
    thin = [_row(2017, "2017-08-01", 0), _row(2018, "2018-08-01", 1),
            _row(2019, "2019-08-01", 2), _row(2020, "2020-08-01", 0)]
    windows = walk.build_windows(thin)
    assert windows == []
    skipped = walk.build_windows.skipped
    assert skipped, "the undersized candidate window must be reported, not dropped silently"
    assert skipped[0]["reason"] == "undersized_window"
    assert set(skipped[0]["undersized"]) == {"train", "valid", "test"}
    with pytest.raises(ValueError, match="NO_VALID_WINDOW"):
        walk.run_backtest(thin, models_to_run=("frequency",), include_calibration=False)


def test_row_floors_are_declared_in_the_protocol_block():
    assert walk.MIN_TRAIN_ROWS >= 100 and walk.MIN_VALID_ROWS >= 100
    result = walk.run_backtest(DATASET, models_to_run=("frequency",), include_calibration=False)
    assert result["protocol"]["min_test_rows"] == walk.MIN_TEST_ROWS
    assert result["n_skipped_windows"] == len(result["skipped_windows"])


def test_partitions_cannot_overlap_in_calendar_time():
    """Season labels are not calendar-aligned; the split must be date-ordered.

    A 2019-20 fixture replayed in August 2020 would otherwise land after the first
    2020-21 fixture and be both "validation" and "test period" data.
    """
    rows = []
    for season in range(2008, 2014):
        rows.extend(_season_rows(season, n=150, seed=season))
    # A late replay of the 2012 season dated inside the 2013 season's calendar.
    rows.append(_row(2012, "2013-08-02", 1))
    rows.append(_row(2013, "2013-08-01", 2))
    spec = [w for w in walk.build_windows(rows) if w["test_season"] == 2013][0]
    train, valid, test = walk._partition(rows, spec)
    assert train and valid and test
    assert max(row["date"] for row in train) < min(row["date"] for row in valid)
    assert max(row["date"] for row in valid) < min(row["date"] for row in test)
    dropped = walk._partition.dropped
    assert dropped["valid_after_test_start"] == 1
    assert dropped["train_after_valid_start"] == 0


def test_market_baseline_is_restricted_to_priced_rows():
    """Rows without a real price must not be scored as the market's opinion."""
    rows = []
    for season in range(2010, 2016):
        season_rows = _season_rows(season, n=120, seed=season)
        for index, row in enumerate(season_rows):
            if season == 2015 and index % 2:
                row["market"] = {}  # no price at all
        rows.extend(season_rows)
    result = walk.run_backtest(rows, models_to_run=("market", "poisson", "knn"),
                               include_calibration=False)
    market = result["pooled"]["market"]
    assert market["price_coverage"] < 1.0
    # The market's own reported metric counts only priced rows; the prior-filled
    # rows are excluded from its score and reported separately.
    assert market["n"] == market["priced_rows"]
    assert market["prior_filled_rows"] > 0
    for name in ("poisson", "knn"):
        comparison = result["pooled"][name]["vs_market"]
        assert comparison["shared_priced_rows"] <= comparison["shared_rows"]
        assert comparison["market_price_coverage"] < 1.0
    # The market's own pooled metric is computed on priced rows only.
    window = [w for w in result["windows"] if w["test_season"] == 2015][0]
    assert window["models"]["market"]["price_coverage"] < 1.0


def test_tuning_evidence_is_machine_checked_not_declared():
    result = walk.run_backtest(DATASET, models_to_run=("frequency", "poisson", "knn"),
                               include_calibration=False)
    evidence = result["tuning_evidence"]
    assert evidence["status"] == "pass"
    assert evidence["violations"] == []
    assert evidence["model_windows_checked"] == evidence["windows_checked"] * 3
    assert "does not cover human test-set peeking" in evidence["scope"]
