"""As-of (no-leakage) pre-match features for the V3 research models.

Every feature for a match is built from matches that finished strictly before
that match's date, in chronological order.  The builder walks the match list
once, so the cost is linear and the leakage boundary is structural rather than
conventional:

    for row in chronological_order:
        features[row] = snapshot(state)      # state contains only past matches
        state.update(row)                    # current match becomes past here

Anything the current match reveals (goals, half-time score, shots, cards) is
consumed only *after* its features are captured.  Closing odds are stored as a
separate market baseline and are never placed in the feature matrix, so a
market-blended model can be compared against a genuinely independent one.

Strengths derived from shots on target are named ``sot_proxy_*`` and are never
labelled xG: the club source publishes no xG column.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date as _date
from typing import Iterable

DOMAINS = ("club", "international")

# Half-life in days for the exponentially weighted strength summaries.  Chosen a
# priori (not tuned on any evaluation window) and held fixed for every model.
CONFIG = {
    "club": {
        "half_life_days": 240.0,
        "elo_k": 20.0,
        "elo_home_advantage": 45.0,
        "elo_initial": 1500.0,
        "form_window": 6,
        "prior_weight": 6.0,
    },
    "international": {
        "half_life_days": 540.0,
        "elo_k": 20.0,
        "elo_home_advantage": 60.0,
        "elo_initial": 1500.0,
        "form_window": 6,
        "prior_weight": 4.0,
    },
}

FEATURE_NAMES = (
    "elo_diff",
    "elo_home",
    "elo_away",
    "attack_home",
    "defence_away",
    "attack_away",
    "defence_home",
    "strength_diff",
    "attack_diff",
    "defence_diff",
    "form_points_home",
    "form_points_away",
    "form_gd_home",
    "form_gd_away",
    "form_diff",
    "rest_days_home",
    "rest_days_away",
    "rest_diff",
    "home_adv_flag",
    "neutral_flag",
    "sot_proxy_for_home",
    "sot_proxy_against_home",
    "sot_proxy_for_away",
    "sot_proxy_against_away",
    "sot_diff",
    "matches_home",
    "matches_away",
    "league_home_goals",
    "league_away_goals",
    "tier",
)

RESULT_LABELS = {"H": 0, "D": 1, "A": 2}
RESULT_NAMES = ("主胜", "平", "客胜")


def _day(value) -> int:
    """Days since the epoch for an ISO date string (integer, timezone-free)."""
    if isinstance(value, _date):
        return value.toordinal()
    text = str(value)[:10]
    year, month, day = (int(part) for part in text.split("-"))
    return _date(year, month, day).toordinal()


class _TeamState:
    """Decayed accumulators for one team in one domain."""

    __slots__ = ("weight", "scored", "conceded", "sot_for", "sot_against",
                 "matches", "last_day", "last_match_day", "form",
                 "elo", "home_scored", "home_conceded", "away_scored",
                 "away_conceded", "home_matches", "away_matches")

    def __init__(self, elo: float):
        self.weight = 0.0
        self.scored = 0.0
        self.conceded = 0.0
        self.sot_for = 0.0
        self.sot_against = 0.0
        self.matches = 0.0
        self.last_day = None
        self.last_match_day = None
        self.form = []
        self.elo = elo
        self.home_scored = self.home_conceded = 0.0
        self.away_scored = self.away_conceded = 0.0
        self.home_matches = self.away_matches = 0.0

    def decay(self, day: int, half_life: float) -> None:
        if self.last_day is None:
            self.last_day = day
            return
        gap = day - self.last_day
        if gap > 0:
            factor = 0.5 ** (gap / half_life)
            for name in ("weight", "scored", "conceded", "sot_for", "sot_against",
                         "matches", "home_scored", "home_conceded", "away_scored",
                         "away_conceded", "home_matches", "away_matches"):
                setattr(self, name, getattr(self, name) * factor)
            self.last_day = day


class _Domain:
    def __init__(self, config: dict, name: str):
        self.name = name
        self.config = config
        self.teams: dict[str, _TeamState] = {}
        self.league_weight = 0.0
        self.league_home_goals = 0.0
        self.league_away_goals = 0.0
        self.league_last_day = None

    # ---- decayed league baseline -------------------------------------
    def _decay_league(self, day: int) -> None:
        half_life = self.config["half_life_days"]
        if self.league_last_day is None:
            self.league_last_day = day
            return
        gap = day - self.league_last_day
        if gap > 0:
            factor = 0.5 ** (gap / half_life)
            self.league_weight *= factor
            self.league_home_goals *= factor
            self.league_away_goals *= factor
            self.league_last_day = day

    def league_average(self) -> tuple[float, float]:
        # A weak prior stops the baseline going to zero before any history exists.
        weight = self.league_weight + self.config["prior_weight"]
        home = (self.league_home_goals + self.config["prior_weight"] * 1.45) / weight
        away = (self.league_away_goals + self.config["prior_weight"] * 1.15) / weight
        return home, away

    # ---- per-team helpers --------------------------------------------
    def team(self, name: str) -> _TeamState:
        state = self.teams.get(name)
        if state is None:
            state = _TeamState(self.config["elo_initial"])
            self.teams[name] = state
        return state

    def _decayed(self, state: _TeamState, day: int, half_life: float) -> None:
        state.decay(day, half_life)

    def snapshot(self, name: str, day: int) -> dict:
        """Strength view for a team using only history up to ``day`` (exclusive)."""
        half_life = self.config["half_life_days"]
        prior = self.config["prior_weight"]
        state = self.team(name)
        self._decayed(state, day, half_life)
        league_home, league_away = self.league_average()
        league_mean = 0.5 * (league_home + league_away)
        weight = state.weight + prior
        scored = (state.scored + prior * league_mean) / weight
        conceded = (state.conceded + prior * league_mean) / weight
        attack = scored / league_mean if league_mean else 1.0
        defence = conceded / league_mean if league_mean else 1.0
        sot_for = (state.sot_for + prior * 4.0) / weight
        sot_against = (state.sot_against + prior * 4.0) / weight
        form_window = self.config["form_window"]
        recent = state.form[-form_window:] if state.form else []
        # ``state.form`` holds (goals_for, goals_against) pairs, so the result code
        # has to be derived from the goals.  The earlier code compared the pair
        # against "W"/"D"/"L" strings, which could never match, and silently made
        # form_points and form_diff constant zero for every row.
        points = sum(3 if gf > ga else 1 if gf == ga else 0 for gf, ga in recent)
        goals_for = sum(gf for gf, _ in recent)
        goals_against = sum(ga for _, ga in recent)
        return {
            "elo": state.elo,
            "attack": attack,
            "defence": defence,
            "form_points": points,
            "form_gd": goals_for - goals_against,
            "matches": state.matches,
            "sot_for": sot_for,
            "sot_against": sot_against,
            "rest_days": (day - state.last_match_day) if state.last_match_day is not None else None,
            "home_matches": state.home_matches,
            "away_matches": state.away_matches,
        }

    def update(self, *, day: int, home: str, away: str, home_goals: int, away_goals: int,
               neutral: bool, sot_home=None, sot_away=None, tier_matches: bool = True) -> None:
        half_life = self.config["half_life_days"]
        elo_k = self.config["elo_k"]
        advantage = 0.0 if neutral else self.config["elo_home_advantage"]
        hs, as_ = self.team(home), self.team(away)
        self._decayed(hs, day, half_life)
        self._decayed(as_, day, half_life)
        expected = 1.0 / (1.0 + 10.0 ** (-(hs.elo + advantage - as_.elo) / 400.0))
        score = 1.0 if home_goals > away_goals else 0.5 if home_goals == away_goals else 0.0
        margin = abs(home_goals - away_goals)
        mult = min(2.0, 1.0 + margin / 4.0)
        hs.elo += elo_k * mult * (score - expected)
        as_.elo -= elo_k * mult * (score - expected)

        hs.form.append((home_goals, away_goals))
        as_.form.append((away_goals, home_goals))
        # Only the trailing ``form_window`` matches are ever read; trimming keeps
        # the state bounded over a 16-season replay.
        limit = int(self.config["form_window"])
        del hs.form[:-limit]
        del as_.form[:-limit]

        for state, scored, conceded, sot_for, sot_against in (
            (hs, home_goals, away_goals, sot_home, sot_away),
            (as_, away_goals, home_goals, sot_away, sot_home),
        ):
            state.weight += 1.0
            state.matches += 1.0
            state.scored += scored
            state.conceded += conceded
            state.sot_for += sot_for if sot_for is not None else 4.0
            state.sot_against += sot_against if sot_against is not None else 4.0
            state.last_match_day = day
            if state is hs:
                state.home_scored += scored
                state.home_conceded += conceded
                state.home_matches += 1.0
            else:
                state.away_scored += scored
                state.away_conceded += conceded
                state.away_matches += 1.0
        self._decay_league(day)
        self.league_weight += 1.0
        self.league_home_goals += home_goals
        self.league_away_goals += away_goals

    def model_lambdas(self, home: str, away: str, day: int) -> tuple[float, float, float, float]:
        """Independent-model expected goals from shrunk attack/defence strength.

        Returns (lambda_home, lambda_away, attack_home, defence_away) style tuple
        flattened to (lambda_home, lambda_away, strength_product, league_mean).
        """
        view_home = self.snapshot(home, day)
        view_away = self.snapshot(away, day)
        league_home, league_away = self.league_average()
        lambda_home = league_home * view_home["attack"] * view_away["defence"]
        lambda_away = league_away * view_away["attack"] * view_home["defence"]
        lambda_home = min(max(lambda_home, 0.15), 5.5)
        lambda_away = min(max(lambda_away, 0.12), 5.5)
        return lambda_home, lambda_away, view_home["attack"] * view_away["defence"], 0.5 * (league_home + league_away)


def _normalise_rows(matches: Iterable[dict], domain: str) -> list[dict]:
    rows = []
    for match in matches:
        if match.get("home_goals") is None or match.get("away_goals") is None:
            continue
        if domain == "international" and not match.get("label_90min_reliable", 1):
            continue
        rows.append({
            "match_id": match["match_id"],
            "date": str(match["date"])[:10],
            "day": _day(match["date"]),
            "home": match["home"],
            "away": match["away"],
            "home_goals": int(match["home_goals"]),
            "away_goals": int(match["away_goals"]),
            "neutral": bool(match.get("neutral", 0)),
            "sot_home": match.get("shots_on_target_home"),
            "sot_away": match.get("shots_on_target_away"),
            "tier": int(match.get("tier", 1) or 1),
            "season_start": match.get("season_start"),
            "division": match.get("division"),
            "result": match.get("result"),
            "market": {
                "odds_1x2_home": match.get("odds_1x2_home"),
                "odds_1x2_draw": match.get("odds_1x2_draw"),
                "odds_1x2_away": match.get("odds_1x2_away"),
                "odds_avg_home": match.get("odds_avg_home"),
                "odds_avg_draw": match.get("odds_avg_draw"),
                "odds_avg_away": match.get("odds_avg_away"),
                "odds_over25": match.get("odds_over25"),
                "odds_under25": match.get("odds_under25"),
            },
        })
    rows.sort(key=lambda row: (row["day"], str(row["match_id"])))
    return rows


def build_features(matches: Iterable[dict], domain: str = "club") -> list[dict]:
    """Return one feature row per match, each built strictly from earlier *dates*.

    Matches are processed in day groups: all rows of day D see only the state
    produced by days < D.  This is deliberately stricter than "earlier in the
    sorted list", because same-day fixtures in other divisions are not knowable
    when a ticket is priced and their results must never leak into a sibling
    match's features.
    """
    if domain not in DOMAINS:
        raise ValueError("UNKNOWN_DOMAIN:" + str(domain))
    rows = _normalise_rows(matches, domain)
    engine = _Domain(CONFIG[domain], domain)
    out = []
    index = 0
    while index < len(rows):
        day = rows[index]["day"]
        stop = index
        while stop < len(rows) and rows[stop]["day"] == day:
            stop += 1
        batch = rows[index:stop]
        pending = []
        for row in batch:
            home_view = engine.snapshot(row["home"], day)
            away_view = engine.snapshot(row["away"], day)
            league_home, league_away = engine.league_average()
            rest_home = home_view["rest_days"]
            rest_away = away_view["rest_days"]
            features = {
                "elo_diff": home_view["elo"] - away_view["elo"],
                "elo_home": home_view["elo"],
                "elo_away": away_view["elo"],
                "attack_home": home_view["attack"],
                "defence_away": away_view["defence"],
                "attack_away": away_view["attack"],
                "defence_home": home_view["defence"],
                "strength_diff": home_view["attack"] * away_view["defence"]
                                 - away_view["attack"] * home_view["defence"],
                "attack_diff": home_view["attack"] - away_view["attack"],
                "defence_diff": home_view["defence"] - away_view["defence"],
                "form_points_home": float(home_view["form_points"]),
                "form_points_away": float(away_view["form_points"]),
                "form_gd_home": float(home_view["form_gd"]),
                "form_gd_away": float(away_view["form_gd"]),
                "form_diff": float(home_view["form_points"] - away_view["form_points"]),
                "rest_days_home": float(min(rest_home, 60) if rest_home is not None else 60),
                "rest_days_away": float(min(rest_away, 60) if rest_away is not None else 60),
                "rest_diff": float((min(rest_home, 60) if rest_home is not None else 60)
                                   - (min(rest_away, 60) if rest_away is not None else 60)),
                "home_adv_flag": 0.0 if row["neutral"] else 1.0,
                "neutral_flag": 1.0 if row["neutral"] else 0.0,
                "sot_proxy_for_home": home_view["sot_for"],
                "sot_proxy_against_home": home_view["sot_against"],
                "sot_proxy_for_away": away_view["sot_for"],
                "sot_proxy_against_away": away_view["sot_against"],
                "sot_diff": home_view["sot_for"] - away_view["sot_for"],
                "matches_home": home_view["matches"],
                "matches_away": away_view["matches"],
                "league_home_goals": league_home,
                "league_away_goals": league_away,
                "tier": float(row["tier"]),
            }
            if row["result"] in RESULT_LABELS:
                label = RESULT_LABELS[row["result"]]
            elif row["home_goals"] > row["away_goals"]:
                label = 0
            elif row["home_goals"] == row["away_goals"]:
                label = 1
            else:
                label = 2
            lambda_home, lambda_away, _, _ = engine.model_lambdas(row["home"], row["away"], day)
            pending.append({
                "match_id": row["match_id"],
                "date": row["date"],
                "domain": domain,
                "home": row["home"],
                "away": row["away"],
                "home_goals": row["home_goals"],
                "away_goals": row["away_goals"],
                "label": label,
                "season_start": row["season_start"],
                "division": row["division"],
                "features": features,
                "market": row["market"],
                "lambda_home": lambda_home,
                "lambda_away": lambda_away,
            })
        out.extend(pending)
        # Only after every same-day feature row is captured does the day become
        # history.
        for row in batch:
            engine.update(day=day, home=row["home"], away=row["away"],
                          home_goals=row["home_goals"], away_goals=row["away_goals"],
                          neutral=row["neutral"], sot_home=row["sot_home"],
                          sot_away=row["sot_away"])
        index = stop
    return out


def to_matrix(rows: list[dict], names: tuple[str, ...] = FEATURE_NAMES):
    """Dense feature matrix + label vector, using numpy."""
    import numpy as np

    matrix = np.empty((len(rows), len(names)), dtype=float)
    labels = np.empty(len(rows), dtype=int)
    for i, row in enumerate(rows):
        source = row["features"]
        for j, name in enumerate(names):
            value = source.get(name)
            matrix[i, j] = float("nan") if value is None else float(value)
        labels[i] = int(row["label"])
    return matrix, labels


def describe(rows: list[dict]) -> dict:
    """Cheap integrity summary used by the dataset report and its tests."""
    if not rows:
        return {"rows": 0}
    by_domain = defaultdict(int)
    by_season = defaultdict(int)
    labels = [0, 0, 0]
    for row in rows:
        by_domain[row["domain"]] += 1
        by_season[str(row.get("season_start"))] += 1
        labels[row["label"]] += 1
    return {
        "rows": len(rows),
        "first_date": min(row["date"] for row in rows),
        "last_date": max(row["date"] for row in rows),
        "by_domain": dict(by_domain),
        "by_season_start": dict(sorted(by_season.items())),
        "labels": {"主胜": labels[0], "平": labels[1], "客胜": labels[2]},
        "label_share": {"主胜": labels[0] / len(rows), "平": labels[1] / len(rows),
                        "客胜": labels[2] / len(rows)},
    }


def leakage_probe(rows: list[dict], matches: list[dict], domain: str, *, limit: int = 4000) -> dict:
    """Prove no feature used a match on or after its own date.

    Two independent checks, both linear in the number of matches:

    * ``replay``: one forward Elo replay over the chronological match list,
      recording the rating pair *before* each match is applied, then compared
      with the builder's stored ``elo_diff``.  A builder that peeked forward
      could not match a strictly causal replay.
    * ``perturbation``: on a sampled subset, every match on/after the target's
      date has its goals replaced by a deliberately absurd score and the feature
      builder is rerun; the target's own feature row must be byte-identical.
    """
    ordered = _normalise_rows(matches, domain)
    ratings = defaultdict(lambda: CONFIG[domain]["elo_initial"])
    expected = {}
    index = 0
    while index < len(ordered):
        day = ordered[index]["day"]
        stop = index
        start_ratings = defaultdict(lambda: CONFIG[domain]["elo_initial"], ratings)
        while stop < len(ordered) and ordered[stop]["day"] == day:
            stop += 1
        for match in ordered[index:stop]:
            expected[(day, match["match_id"])] = (
                start_ratings[match["home"]] - start_ratings[match["away"]],
                start_ratings[match["home"]],
                start_ratings[match["away"]],
            )
        for match in ordered[index:stop]:
            advantage = 0.0 if match["neutral"] else CONFIG[domain]["elo_home_advantage"]
            exp = 1.0 / (1.0 + 10.0 ** (-(ratings[match["home"]] + advantage - ratings[match["away"]]) / 400.0))
            score = 1.0 if match["home_goals"] > match["away_goals"] else 0.5 if match["home_goals"] == match["away_goals"] else 0.0
            mult = min(2.0, 1.0 + abs(match["home_goals"] - match["away_goals"]) / 4.0)
            change = CONFIG[domain]["elo_k"] * mult * (score - exp)
            ratings[match["home"]] += change
            ratings[match["away"]] -= change
        index = stop

    elo_gap = 0.0
    mismatches = []
    for row in rows:
        key = (_day(row["date"]), row["match_id"])
        if key not in expected:
            mismatches.append({"match_id": row["match_id"], "reason": "source_match_missing"})
            continue
        gap, home_rating, away_rating = expected[key]
        diff = abs(gap - row["features"]["elo_diff"])
        elo_gap = max(elo_gap, diff)
        if diff > 1e-6:
            mismatches.append({"match_id": row["match_id"], "expected": gap,
                               "actual": row["features"]["elo_diff"]})

    # ---- perturbation check -------------------------------------------
    ordered_by_day = defaultdict(list)
    for index, match in enumerate(ordered):
        ordered_by_day[match["day"]].append(index)
    days = sorted(ordered_by_day)
    sampled = rows[:1] + rows[len(rows) // 2: len(rows) // 2 + 1] + rows[-1:] if rows else []
    original_ids = {m.get("match_id") for m in ordered}
    perturb_failures = []
    checked = 0
    for target in sampled:
        cutoff = _day(target["date"])
        mutated = [dict(m) for m in matches]
        for match in mutated:
            mid = match.get("match_id")
            if mid not in original_ids:
                continue
            if _day(match["date"]) >= cutoff and mid != target["match_id"]:
                # Absurd, impossible scores after the cutoff.
                match["home_goals"] = 17
                match["away_goals"] = 12
                if "shots_on_target_home" in match:
                    match["shots_on_target_home"] = 40
                    match["shots_on_target_away"] = 35
        rebuilt = build_features(mutated, domain)
        found = next((row for row in rebuilt if row["match_id"] == target["match_id"]), None)
        checked += 1
        if found is None:
            perturb_failures.append({"match_id": target["match_id"], "reason": "target_disappeared"})
            continue
        before, after = target["features"], found["features"]
        changed = [name for name in before
                   if isinstance(before[name], (int, float)) and isinstance(after.get(name), (int, float))
                   and abs(float(before[name]) - float(after[name])) > 1e-9]
        if changed:
            perturb_failures.append({"match_id": target["match_id"], "changed_features": changed})
    return {
        "checked": len(rows),
        "elo_replay_max_abs_diff": elo_gap,
        "replay_mismatches": mismatches[:10],
        "replay_mismatch_count": len(mismatches),
        "perturbation_cases": checked,
        "perturbation_failures": perturb_failures,
        "sampled_days": [days[0], days[len(days) // 2], days[-1]] if days else [],
        "status": "pass" if not mismatches and not perturb_failures else "fail",
    }


if __name__ == "__main__":
    import argparse
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sporttery_club_data as club
    import sporttery_dataset as dataset

    parser = argparse.ArgumentParser(description="Build V3 as-of feature rows")
    parser.add_argument("--db", type=Path, default=club.DB_PATH)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--domain", choices=DOMAINS + ("both",), default="both")
    args = parser.parse_args()
    payload = {}
    if args.domain in ("club", "both"):
        club_matches = club.load_club_matches(db_path=args.db)
        rows = build_features(club_matches, "club")
        payload["club"] = {"summary": describe(rows), "leakage": leakage_probe(rows, club_matches, "club")}
    if args.domain in ("international", "both"):
        intl = dataset.load_matches(db_path=args.db)
        rows = build_features(intl, "international")
        payload["international"] = {"summary": describe(rows),
                                    "leakage": leakage_probe(rows, intl, "international")}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.out)
    print(json.dumps(payload, ensure_ascii=False, indent=1)[:1200])
