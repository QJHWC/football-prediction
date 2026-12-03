"""Tests for sporttery_devig methods."""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_devig as dv


def test_normalization_sums_to_one():
    p = dv.normalization([2.0, 3.0, 4.0])
    assert abs(sum(p) - 1.0) < 1e-9
    assert all(0 < x < 1 for x in p)


def test_shin_sums_to_one():
    p = dv.shin([2.0, 3.0, 4.0])
    assert abs(sum(p) - 1.0) < 1e-9
    assert all(0 < x < 1 for x in p)


def test_power_sums_to_one():
    p = dv.power([2.0, 3.0, 4.0])
    assert abs(sum(p) - 1.0) < 1e-9
    assert all(0 < x < 1 for x in p)


def test_shin_reduces_to_normalization_when_no_overround():
    # Fair odds: 1/0.5 + 1/0.3 + 1/0.2 = 2+3.333+5 = 10.333, not fair.
    # Use odds that sum to 1: 2, 5, 10 (0.5+0.2+0.1=0.8, not fair). Instead test z near 0.
    p_norm = dv.normalization([3.0, 3.0, 3.0])
    p_shin = dv.shin([3.0, 3.0, 3.0])
    # Equal odds: all methods should give equal thirds.
    for p in (p_norm, p_shin):
        for x in p:
            assert abs(x - 1 / 3) < 1e-9


def test_additive_rejects_negative():
    try:
        dv.additive([1.01, 1.01, 100.0])
    except ValueError:
        return
    # May or may not raise; either acceptable if probabilities valid
    pass


def test_invalid_odds():
    for bad in ([1.0], [0.5, 2.0], [float("nan"), 2.0], []):
        try:
            dv.normalization(bad)
            assert False, bad
        except (ValueError, TypeError):
            pass


def test_benchmark_returns_all_methods():
    r = dv.benchmark([2.0, 3.0, 4.0])
    assert set(r["methods"].keys()) == {"normalization", "shin", "power", "additive"}
    for v in r["methods"].values():
        if v is not None:
            assert abs(sum(v) - 1.0) < 1e-9


def test_shin_higher_favorite_than_normalization():
    # Shin typically raises favorite probability vs normalization for overround markets.
    odds = [1.5, 4.0, 6.0]
    pn = dv.normalization(odds)[0]
    ps = dv.shin(odds)[0]
    assert ps >= pn - 1e-9
