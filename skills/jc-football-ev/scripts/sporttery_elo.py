"""Elo rating baseline for international teams. Time-series, no leakage.

Pure functions. Ratings are updated match-by-match in chronological order.
No future information is used. Neutral venue and home advantage are explicit.
"""

from __future__ import annotations

import math
from collections import defaultdict


def expected_score(rating_a, rating_b, home_advantage=60.0, neutral=False):
    adv = 0.0 if neutral else home_advantage
    return 1.0 / (1.0 + 10.0 ** (-(rating_a + adv - rating_b) / 400.0))


def update(rating_a, rating_b, score_a, k=20.0, home_advantage=60.0, neutral=False, margin=None):
    """Return (new_a, new_b). score_a in {0,0.5,1} for loss/draw/win."""
    ea = expected_score(rating_a, rating_b, home_advantage, neutral)
    eb = 1.0 - ea
    # Optional goal-difference multiplier (capped) for margin of victory.
    mult = 1.0
    if margin is not None:
        mult = min(2.0, 1.0 + abs(margin) / 4.0)
    new_a = rating_a + k * mult * (score_a - ea)
    new_b = rating_b + k * mult * ((1 - score_a) - eb)
    return new_a, new_b


def build_ratings(matches, k=20.0, home_advantage=60.0, initial=1500.0):
    """matches: list of dict with keys date, home, away, home_goals, away_goals, neutral (optional).
    Returns dict team->rating as-of the last match (chronological). Processes in date order."""
    ratings = defaultdict(lambda: initial)
    ordered = sorted(matches, key=lambda m: m["date"])
    for m in ordered:
        a, b = m["home"], m["away"]
        hg, ag = m["home_goals"], m["away_goals"]
        if hg > ag:
            sa = 1.0
        elif hg == ag:
            sa = 0.5
        else:
            sa = 0.0
        neutral = bool(m.get("neutral", False))
        ra, rb = ratings[a], ratings[b]
        na, nb = update(ra, rb, sa, k=k, home_advantage=home_advantage, neutral=neutral,
                        margin=abs(hg - ag))
        ratings[a] = na
        ratings[b] = nb
    return dict(ratings)


def as_of(matches, team, cutoff_date, k=20.0, home_advantage=60.0, initial=1500.0):
    """Rating for team as of cutoff_date (only matches with date < cutoff_date used)."""
    prior = [m for m in matches if m["date"] < cutoff_date]
    r = build_ratings(prior, k=k, home_advantage=home_advantage, initial=initial)
    return r.get(team, initial)


if __name__ == "__main__":
    import json, sys
    if len(sys.argv) < 2:
        print("usage: sporttery_elo.py <matches json>", file=sys.stderr)
        sys.exit(2)
    matches = json.load(open(sys.argv[1]))
    print(json.dumps(build_ratings(matches), ensure_ascii=False, indent=2))
