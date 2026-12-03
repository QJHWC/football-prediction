"""Tests for the v3 research-only calibration API (ece/platt/isotonic/bootstrap/RPS)."""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_calibration as cal


def _overconfident_set():
    """Deliberately overconfident 3-class set: confident picks are only ~55% right."""
    probs = (
        [[0.90, 0.05, 0.05]] * 30 + [[0.05, 0.90, 0.05]] * 20 + [[0.05, 0.05, 0.90]] * 10
    )
    labels = [0] * 22 + [1] * 8 + [1] * 15 + [0] * 5 + [2] * 2 + [0] * 8
    return probs, labels


# --- ece / reliability -----------------------------------------------------

def test_ece_perfectly_calibrated_is_zero():
    probs = [[0.5, 0.5], [0.5, 0.5]]
    labels = [0, 1]
    out = cal.ece(probs, labels)
    assert out["ece"] == pytest.approx(0.0, abs=1e-12)
    assert out["mce"] == pytest.approx(0.0, abs=1e-12)
    assert out["n"] == 2


def test_ece_confident_all_wrong_exceeds_half():
    probs = [[0.92, 0.04, 0.04]] * 10
    labels = [1] * 10
    out = cal.ece(probs, labels, bins=5)
    assert out["ece"] > 0.5
    assert out["mce"] > 0.5


def test_reliability_bins_cover_rows_and_sums():
    probs, labels = _overconfident_set()
    rows = cal.reliability_curve(probs, labels, bins=10)
    assert len(rows) == 10
    assert sum(r["n"] for r in rows) == len(probs)
    assert rows[0]["lower"] == 0.0
    assert rows[-1]["upper"] == 1.0
    for r in rows:
        assert set(r) == {"lower", "upper", "n", "mean_confidence", "mean_accuracy"}
    # a single bin edge set must be returned by ece too
    assert cal.ece(probs, labels, bins=10)["bins"] == rows


# --- platt (multiclass) ----------------------------------------------------

def test_platt_multiclass_improves_log_loss():
    probs, labels = _overconfident_set()
    before = cal.log_loss(probs, labels)
    fit = cal.platt_multiclass(probs, labels, valid_probs=probs)
    after = cal.log_loss(fit["valid_probs"], labels)
    assert fit["fit_n"] == len(probs)
    assert 0.05 <= fit["a"] <= 5.0 and -5.0 <= fit["b"] <= 5.0
    assert after < before
    for row in fit["valid_probs"]:
        assert abs(sum(row) - 1.0) < 1e-9


def test_platt_multiclass_is_deterministic():
    probs, labels = _overconfident_set()
    first = cal.platt_multiclass(probs, labels, valid_probs=probs)
    second = cal.platt_multiclass(probs, labels, valid_probs=probs)
    assert first["a"] == second["a"]
    assert first["b"] == second["b"]
    assert first["valid_probs"] == second["valid_probs"]


def test_platt_multiclass_survives_zero_rows():
    probs = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    labels = [0, 1]
    fit = cal.platt_multiclass(probs, labels, valid_probs=probs)
    for row in fit["valid_probs"]:
        assert math.isfinite(sum(row))


# --- platt (binary) --------------------------------------------------------

def test_platt_binary_is_monotone():
    train = [0.1, 0.2, 0.3, 0.45, 0.6, 0.75, 0.9] * 5
    labels = [0, 0, 0, 0, 1, 1, 1] * 5
    fit = cal.platt_binary(train, labels, valid_probs=[0.05, 0.2, 0.5, 0.8, 0.95])
    out = fit["valid_probs"]
    assert all(0.0 <= p <= 1.0 for p in out)
    assert all(out[i] <= out[i + 1] + 1e-12 for i in range(len(out) - 1))
    assert 0.05 <= fit["a"] <= 5.0 and -5.0 <= fit["b"] <= 5.0


# --- isotonic -------------------------------------------------------------

def test_isotonic_binary_monotone():
    train = [((i % 10) + 1) / 10.0 for i in range(60)]
    labels = [1 if (i % 10) >= 5 else 0 for i in range(60)]
    grid = [(i + 1) / 27.0 for i in range(26)]
    out = cal.isotonic_binary(train, labels, grid)
    assert out["n_train"] == 60 and out["n_valid"] == 26
    vals = out["valid_probs"]
    assert all(0.0 <= v <= 1.0 for v in vals)
    assert all(vals[i] <= vals[i + 1] + 1e-12 for i in range(len(vals) - 1))
    assert "fallback" not in out


def test_isotonic_binary_fallback_on_tiny_data():
    out = cal.isotonic_binary([0.2, 0.4, 0.7], [0, 1, 1], [0.1, 0.5, 0.9])
    assert out["fallback"] == "insufficient_training_data"
    assert out["valid_probs"] == [0.1, 0.5, 0.9]
    assert out["n_train"] == 3 and out["n_valid"] == 3


# --- bootstrap -------------------------------------------------------------

def test_bootstrap_ci_brackets_estimate():
    probs, labels = _overconfident_set()
    out = cal.bootstrap_metric_ci(cal.log_loss, probs, labels, samples=300, seed=7)
    assert out["samples"] == 300
    assert out["low"] <= out["estimate"] <= out["high"]
    assert out["estimate"] == pytest.approx(cal.log_loss(probs, labels))


def test_bootstrap_ci_is_seed_deterministic():
    probs, labels = _overconfident_set()
    a = cal.bootstrap_metric_ci(cal.log_loss, probs, labels, samples=100, seed=3)
    b = cal.bootstrap_metric_ci(cal.log_loss, probs, labels, samples=100, seed=3)
    assert (a["low"], a["high"]) == (b["low"], b["high"])


# --- ranked probability score ---------------------------------------------

def test_rps_hand_computed_example():
    # outcome 0 with probs [0.5, 0.3, 0.2]:
    # ((0.5-1)^2 + ((0.5+0.3)-1)^2) / 2 = (0.25 + 0.04) / 2
    expected = ((0.5 - 1) ** 2 + (0.8 - 1) ** 2) / 2
    assert cal.ranked_probability_score([[0.5, 0.3, 0.2]], [0]) == pytest.approx(expected)


def test_rps_zero_for_perfect_prediction():
    assert cal.ranked_probability_score([[1.0, 0.0, 0.0]], [0]) == pytest.approx(0.0)


# --- validation errors -----------------------------------------------------

def test_value_errors_are_machine_readable():
    with pytest.raises(ValueError, match="EMPTY_INPUT"):
        cal.ece([], [])
    with pytest.raises(ValueError, match="PROBS_LABELS_LENGTH_MISMATCH"):
        cal.ece([[0.5, 0.5]], [0, 1])
    with pytest.raises(ValueError, match="INVALID_LABEL"):
        cal.ece([[0.5, 0.5]], [2])
    with pytest.raises(ValueError, match="INVALID_LABEL"):
        cal.reliability_curve([[0.5, 0.5]], [-1])
    with pytest.raises(ValueError, match="INVALID_LABEL"):
        cal.platt_binary([0.4, 0.6], [0, 2])
    with pytest.raises(ValueError, match="PROBS_LABELS_LENGTH_MISMATCH"):
        cal.platt_multiclass([[0.5, 0.5]], [0, 1])
    with pytest.raises(ValueError, match="EMPTY_INPUT"):
        cal.isotonic_binary([], [], [0.5])
    with pytest.raises(ValueError, match="EMPTY_INPUT"):
        cal.bootstrap_metric_ci(cal.log_loss, [], [])
    with pytest.raises(ValueError, match="INVALID_LABEL"):
        cal.bootstrap_metric_ci(cal.log_loss, [[0.5, 0.5]], [1.5])
    with pytest.raises(ValueError, match="INVALID_LABEL"):
        cal.ranked_probability_score([[0.5, 0.5]], [5])
    with pytest.raises(ValueError, match="INVALID_BINS"):
        cal.ece([[0.5, 0.5]], [0], bins=0)
    with pytest.raises(ValueError, match="INVALID_SAMPLES"):
        cal.bootstrap_metric_ci(cal.log_loss, [[0.5, 0.5]], [0], samples=0)
    with pytest.raises(ValueError, match="CLASS_COUNT_MISMATCH"):
        cal.platt_multiclass([[0.5, 0.5]], [0], valid_probs=[[0.4, 0.3, 0.3]])
    with pytest.raises(ValueError, match="INVALID_CONFIDENCE"):
        cal.bootstrap_metric_ci(cal.log_loss, [[0.5, 0.5]], [0], confidence=1.0)
