"""Tests for sporttery_elo."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_elo as elo


def test_expected_score_neutral():
    ea = elo.expected_score(1500, 1500, neutral=True)
    assert abs(ea - 0.5) < 1e-9


def test_update_win():
    a, b = elo.update(1500, 1500, 1.0, k=20, neutral=True)
    assert a > 1500
    assert b < 1500


def test_build_ratings_chronological():
    matches = [
        {"date": "2020-01-01", "home": "A", "away": "B", "home_goals": 2, "away_goals": 0},
        {"date": "2020-02-01", "home": "B", "away": "A", "home_goals": 1, "away_goals": 1},
    ]
    r = elo.build_ratings(matches)
    assert r["A"] != 1500 or r["B"] != 1500


def test_as_of_no_leakage():
    matches = [
        {"date": "2020-01-01", "home": "A", "away": "B", "home_goals": 2, "away_goals": 0},
        {"date": "2020-06-01", "home": "A", "away": "B", "home_goals": 0, "away_goals": 3},
    ]
    r1 = elo.as_of(matches, "A", "2020-02-01")
    r2 = elo.as_of(matches, "A", "2020-07-01")
    # Rating should differ because second match included only in r2.
    assert r1 != r2


def test_neutral_no_home_advantage():
    a, b = elo.update(1500, 1500, 0.5, k=20, neutral=True)
    assert abs(a - 1500) < 1e-9
    assert abs(b - 1500) < 1e-9
