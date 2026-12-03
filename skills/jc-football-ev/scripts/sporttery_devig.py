"""Devig methods for converting bookmaker odds into probability estimates.

Research module for V3.0. Implements three methods compared in the literature:
- multiplicative normalization (baseline)
- Shin (Shin 1993, Strumbelj 2014)
- Power (Clarke et al. 2017)

All methods are pure functions over odds. They are NOT production probabilities.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Sequence


def _validate_odds(odds: Sequence[float]) -> list[float]:
    if not isinstance(odds, (list, tuple)):
        raise TypeError("odds must be a sequence of floats")
    out = [float(x) for x in odds]
    if len(out) < 2:
        raise ValueError("at least two outcomes required")
    if any(not math.isfinite(x) or x <= 1.0 for x in out):
        raise ValueError("all odds must be finite and > 1")
    return out


def normalization(odds: Sequence[float]) -> list[float]:
    odds = _validate_odds(odds)
    inv = [1.0 / o for o in odds]
    s = math.fsum(inv)
    return [x / s for x in inv]


def shin(odds: Sequence[float], tol: float = 1e-12, max_iter: int = 1000) -> list[float]:
    odds = _validate_odds(odds)
    q = [1.0 / o for o in odds]

    def f(z):
        if z >= 1.0:
            return float("inf")
        denom = 2.0 * (1.0 - z)
        total = 0.0
        for qi in q:
            total += (math.sqrt(z * z + 4.0 * (1.0 - z) * qi * qi) - z) / denom
        return total - 1.0

    lo, hi = 0.0, 1.0 - tol
    if f(lo) * f(hi) > 0:
        return normalization(odds)
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        if f(mid) == 0:
            lo = hi = mid
            break
        if f(lo) * f(mid) <= 0:
            hi = mid
        else:
            lo = mid
        if hi - lo < tol:
            break
    z = 0.5 * (lo + hi)
    denom = 2.0 * (1.0 - z)
    probs = [(math.sqrt(z * z + 4.0 * (1.0 - z) * qi * qi) - z) / denom for qi in q]
    s = math.fsum(probs)
    return [p / s for p in probs]


def power(odds: Sequence[float], tol: float = 1e-12, max_iter: int = 1000) -> list[float]:
    odds = _validate_odds(odds)
    q = [1.0 / o for o in odds]

    def g(k):
        return math.fsum(qi ** k for qi in q) - 1.0

    lo, hi = 0.0, 5.0
    if g(lo) * g(hi) > 0:
        return normalization(odds)
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        if g(mid) == 0:
            lo = hi = mid
            break
        if g(lo) * g(mid) <= 0:
            hi = mid
        else:
            lo = mid
        if hi - lo < tol:
            break
    k = 0.5 * (lo + hi)
    probs = [qi ** k for qi in q]
    s = math.fsum(probs)
    return [p / s for p in probs]


def additive(odds: Sequence[float]) -> list[float]:
    odds = _validate_odds(odds)
    inv = [1.0 / o for o in odds]
    s = math.fsum(inv)
    margin = s - 1.0
    n = len(odds)
    probs = [p - margin / n for p in inv]
    if any(p <= 0 for p in probs):
        raise ValueError("additive method yields non-positive probability")
    s2 = math.fsum(probs)
    return [p / s2 for p in probs]


METHODS = {"normalization": normalization, "shin": shin, "power": power, "additive": additive}


def benchmark(odds: Sequence[float]) -> dict:
    odds = _validate_odds(odds)
    out = {}
    for name, fn in METHODS.items():
        try:
            out[name] = fn(odds)
        except (ValueError, OverflowError):
            out[name] = None
    return {"odds": odds, "methods": out}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: sporttery_devig.py <json odds array>", file=sys.stderr)
        sys.exit(2)
    odds = json.loads(sys.argv[1])
    print(json.dumps(benchmark(odds), ensure_ascii=False, indent=2))