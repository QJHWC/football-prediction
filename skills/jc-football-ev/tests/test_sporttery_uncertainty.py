"""Tests for the V3 uncertainty, drift and disagreement diagnostics.

These are diagnostics, not model quality: the tests assert that the numbers are
computed correctly and that the module refuses to invent a confidence interval
from a single window or from too few observations.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_uncertainty as uncertainty

np = pytest.importorskip("numpy")


def test_window_bootstrap_uses_windows_not_rows():
    values = [1.01, 1.02, 0.99, 1.03, 1.00]
    result = uncertainty.window_bootstrap_ci(values, samples=500, seed=5)
    assert result["unit"] == "window"
    assert result["n_windows"] == 5
    assert result["mean"] == pytest.approx(sum(values) / 5)
    assert result["low"] <= result["mean"] <= result["high"]


def test_window_bootstrap_is_reproducible():
    values = [1.01, 1.02, 0.99, 1.03]
    first = uncertainty.window_bootstrap_ci(values, samples=300, seed=3)
    second = uncertainty.window_bootstrap_ci(values, samples=300, seed=3)
    assert first["low"] == second["low"]


def test_seeded_bootstrap_brackets_are_not_deterministic_noise():
    """A seed must change the numbers; otherwise the CI is not a distribution."""
    values = [1.01, 1.02, 0.99, 1.03]
    a = uncertainty.window_bootstrap_ci(values, samples=300, seed=1)
    b = uncertainty.window_bootstrap_ci(values, samples=300, seed=2)
    assert a["low"] != b["low"]


def test_single_window_has_zero_spread_and_no_fake_precision():
    result = uncertainty.window_bootstrap_ci([1.02])
    assert result["n_windows"] == 1
    assert result["std"] == 0.0
    assert result["low"] == pytest.approx(1.02)


def test_empty_window_list_is_reported_unsupported():
    assert uncertainty.window_bootstrap_ci([])["status"] == "unsupported"


def test_ranking_stability_counts_per_window_wins():
    metrics = {
        "market": {2013: 0.99, 2014: 0.98, 2015: 1.00},
        "poisson": {2013: 1.02, 2014: 1.01, 2015: 1.01},
    }
    report = uncertainty.ranking_stability(metrics, top=1)
    assert report["windows"] == 3
    assert report["wins"]["market"] == 3
    assert report["wins"]["poisson"] == 0
    assert report["share_in_top"]["market"] == 1.0


def test_ranking_stability_ignores_missing_windows():
    metrics = {"a": {2013: 1.0, 2014: None}, "b": {2013: 1.1, 2014: 1.05}}
    report = uncertainty.ranking_stability(metrics, top=1)
    assert report["windows"] == 2
    assert report["wins"]["a"] == 1
    assert report["wins"]["b"] == 1


def test_psi_is_zero_for_an_identical_distribution():
    generator = np.random.default_rng(9)
    sample = generator.normal(0, 1, 500)
    result = uncertainty.psi(sample, sample)
    assert result["psi"] == pytest.approx(0.0, abs=1e-9)
    assert result["band"] == "stable"


def test_psi_detects_a_material_shift():
    generator = np.random.default_rng(9)
    old = generator.normal(0, 1, 500)
    new = generator.normal(4, 1, 500)
    result = uncertainty.psi(old, new)
    assert result["psi"] > uncertainty.PSI_BANDS["moderate"]
    assert result["band"] == "material"


def test_psi_refuses_thin_samples():
    result = uncertainty.psi([0.1, 0.2], [0.3, 0.4])
    assert result["status"] == "insufficient"


def test_drift_report_runs_over_feature_rows():
    rows = []
    for season in (2010, 2011, 2024, 2025):
        for index in range(40):
            rows.append({"date": f"{season}-08-01", "season_start": season,
                         "features": {"elo_diff": float(index % 5) + (season - 2010) * 0.1,
                                      "attack_diff": float(index % 3)}})
    report = uncertainty.drift_report(rows, ("elo_diff", "attack_diff"))
    assert report["reference_seasons"] == [2010, 2011]
    assert report["current_seasons"] == [2024, 2025]
    assert report["verdict"] in ("no_material_shift", "distribution_shift_detected")
    assert "elo_diff" in report["features"]


def test_disagreement_report_measures_total_variation_distance():
    independent = np.array([[0.6, 0.2, 0.2], [0.3, 0.3, 0.4]])
    market = np.array([[0.45, 0.30, 0.25], [0.30, 0.30, 0.40]])
    labels = np.array([0, 2])
    report = uncertainty.disagreement_report(independent, market, labels)
    expected = 0.5 * (abs(0.6 - 0.45) + abs(0.2 - 0.3) + abs(0.2 - 0.25))
    assert report["mean_tvd"] == pytest.approx((expected + 0.0) / 2, abs=1e-9)
    assert report["largest_disagreements"][0]["tvd"] == pytest.approx(expected)


def test_disagreement_report_flags_shape_mismatch():
    with pytest.raises(ValueError, match="SHAPE_MISMATCH"):
        uncertainty.disagreement_report(np.zeros((2, 3)), np.zeros((2, 2)), np.zeros(2))


def test_disagreement_carries_no_edge_claim():
    report = uncertainty.disagreement_report(
        np.array([[0.5, 0.3, 0.2]]), np.array([[0.4, 0.3, 0.3]]), np.array([0]))
    assert "not evidence of edge" in report["note"]


def test_summarise_reads_a_real_artifact_if_present():
    path = (Path(__file__).resolve().parents[3] / "reports" / "research" / "v3"
            / "artifacts" / "walkforward_expanding.json")
    if not path.exists():
        pytest.skip("walk-forward artifact not built")
    document = uncertainty.summarise(path)
    assert document["scheme"] == "expanding"
    assert document["sampling_uncertainty_log_loss"]["market"]["unit"] == "window"
    assert document["ranking_stability"]["windows"] >= 6
    assert json.dumps(document)  # serialisable
