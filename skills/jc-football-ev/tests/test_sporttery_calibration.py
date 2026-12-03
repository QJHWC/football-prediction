"""Tests for sporttery_calibration."""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_calibration as cal


def test_temperature_scale_sums_to_one():
    probs = [[0.5, 0.3, 0.2], [0.1, 0.6, 0.3]]
    out = cal.temperature_scale(probs, 1.5)
    for row in out:
        assert abs(sum(row) - 1.0) < 1e-9


def test_fit_temperature_returns_positive():
    probs = [[0.7, 0.2, 0.1]] * 20 + [[0.2, 0.5, 0.3]] * 20
    labels = [0] * 20 + [1] * 20
    t = cal.fit_temperature(probs, labels)
    assert t > 0


def test_brier_and_logloss():
    probs = [[0.8, 0.1, 0.1], [0.1, 0.8, 0.1]]
    labels = [0, 1]
    assert cal.brier_multiclass(probs, labels) >= 0
    assert cal.log_loss(probs, labels) >= 0
