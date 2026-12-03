"""Tests for sporttery_probability Dixon-Coles additions."""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sporttery_probability as prob


def test_dc_rho_zero_matches_poisson():
    import math
    lh, la, mg = 1.5, 1.2, 12
    home = [math.exp(-lh) * lh ** h / math.factorial(h) for h in range(mg + 1)]
    away = [math.exp(-la) * la ** a / math.factorial(a) for a in range(mg + 1)]
    mass = math.fsum(home) * math.fsum(away)
    a = [[h * aw / mass for aw in away] for h in home]
    b = prob.dixon_coles_distribution(lh, la, 0.0, max_goals=mg)["matrix"]
    for i in range(mg + 1):
        for j in range(mg + 1):
            assert abs(a[i][j] - b[i][j]) < 1e-9


def test_dc_mass_one():
    m = prob.dixon_coles_distribution(1.3, 1.1, -0.1)["matrix"]
    assert abs(sum(sum(row) for row in m) - 1.0) < 1e-9


def test_dc_rho_bounds():
    try:
        prob.dixon_coles_distribution(1.3, 1.1, 1.5)
        assert False
    except ValueError:
        pass


def test_fit_rho_returns_tuple():
    outcomes = [(0, 0), (1, 0), (0, 1), (1, 1), (2, 1), (1, 2)]
    rho, conv = prob.fit_dixon_coles_rho(outcomes, 1.3, 1.1)
    assert isinstance(rho, float)
    assert -0.99 <= rho <= 0.99
    assert isinstance(conv, bool)


def test_fit_rho_insufficient_data():
    rho, conv = prob.fit_dixon_coles_rho([(1, 0)], 1.3, 1.1)
    assert rho == 0.0
    assert conv is False
