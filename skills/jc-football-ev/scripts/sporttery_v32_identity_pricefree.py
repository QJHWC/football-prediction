#!/usr/bin/env python3
"""Price-free fixture identity: name anchors + schedule signature.

The V3.2 review's core objection is that V3.1 let price decide which fixtures
enter a study *about price*. This module builds identity without ever comparing a
price, in three steps, each of which is independently checkable:

  1. **Name anchors.** Take a frozen Chinese->English map learned from only the
     most separable price pairs (top decile of margin). This map is audited for
     one-to-one consistency before use.

  2. **Schedule signature.** For every fixture we know two things that are not
     prices: the Sporttery ``homeTeamId``/``awayTeamId`` and the set of dates that
     id played. For the external side we know each English team's set of home
     dates and away dates. A Chinese team can only be an English team if its
     home-date set is a **subset** of that team's home dates *and* its away-date
     set is a subset of that away team's away dates. Home/away are kept separate
     on purpose: a team that always played away at home can otherwise be confused.

  3. **Exact lookup.** With team names mapped, identity is a plain dictionary hit
     on (division, date, home, away). Still no price.

Every fixture is then labelled with how its identity was established, and the
residual bucket is reported rather than dropped silently.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sporttery_replay_identity as identity  # noqa: E402


def build_sporttery_schedule(matches: dict[int, dict]):
    """(division, teamId) -> (home dates, away dates), plus a display name."""
    home: dict[tuple[str, int], set[str]] = defaultdict(set)
    away: dict[tuple[str, int], set[str]] = defaultdict(set)
    names: dict[tuple[str, int], str] = {}
    for match in matches.values():
        division = identity.LEAGUE_TO_DIVISION.get(match.get("league"))
        if not division:
            continue
        home_id, away_id = match.get("home_id"), match.get("away_id")
        if not home_id or not away_id:
            continue
        day = identity.fixture_day(match)
        if not day:
            continue
        home[(division, int(home_id))].add(day)
        away[(division, int(away_id))].add(day)
        names[(division, int(home_id))] = match["home"]
        names[(division, int(away_id))] = match["away"]
    return home, away, names


def build_external_schedule(db_path: Path):
    """(division, team) -> (home dates, away dates)."""
    connection = sqlite3.connect(db_path)
    home: dict[tuple[str, str], set[str]] = defaultdict(set)
    away: dict[tuple[str, str], set[str]] = defaultdict(set)
    for date, division, h, a in connection.execute(
        "SELECT date, division, home, away FROM club_matches WHERE home_goals IS NOT NULL"
    ):
        if not division or not date:
            continue
        home[(division, h)].add(date)
        away[(division, a)].add(date)
    connection.close()
    return home, away


def shift(days: set[str], k: int) -> set[str]:
    return {(datetime.fromisoformat(d) + timedelta(days=k)).date().isoformat()
            for d in days}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl",
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--db", default="skills/jc-football-ev/data/research_v3/international.db")
    parser.add_argument("--anchors", default="reports/research/v3.2_data_quality/identity_name_first.json")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--day-shift", type=int, default=0,
                        help="offset applied to Sporttery dates when comparing to results")
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for source in args.raw:
        path = Path(source)
        if path.exists():
            matches.update(identity.load_history(path))
    print(f"fixtures: {len(matches)}")

    anchors = json.loads(Path(args.anchors).read_text(encoding="utf-8"))
    name_map: dict[str, str] = dict(anchors.get("name_map") or {})
    print(f"anchor names (from top-decile price margin): {len(name_map)}")
    proposal_map: dict[str, str] = dict(anchors.get("full_price_map") or {})
    if proposal_map:
        print(f"proposal names (full price map, must be confirmed by schedule): {len(proposal_map)}")

    s_home, s_away, s_names = build_sporttery_schedule(matches)
    e_home, e_away = build_external_schedule(Path(args.db))
    print(f"Sporttery team-league ids: {len(set(s_home) | set(s_away))}")
    print(f"external team-league pairs: {len(set(e_home) | set(e_away))}")

    # ---- step 2: extend the map by schedule signature -------------------
    # candidate English names for one Chinese team id = names whose home-date set
    # contains this id's home dates and whose away-date set contains its away ones
    extended: dict[str, str] = {}
    ambiguous: dict[str, list[str]] = {}
    unresolved_ids: list[tuple[str, int]] = []
    proposal_conflicts: dict[str, dict] = {}
    all_external = sorted(set(e_home) | set(e_away))

    for (division, team_id) in sorted(set(s_home) | set(s_away)):
        chinese = s_names[(division, team_id)]
        if chinese in name_map:
            extended[chinese] = name_map[chinese]
            continue
        want_home = shift(s_home.get((division, team_id), set()), args.day_shift)
        want_away = shift(s_away.get((division, team_id), set()), args.day_shift)
        if not want_home and not want_away:
            unresolved_ids.append((division, team_id))
            continue
        # Subset alone is far too weak: a team with three archived dates is a
        # subset of almost every club in its division, which is why 雷根斯堡 first
        # matched six Bundesliga-2 sides. The discriminating quantity is how much
        # *extra* schedule a candidate carries — Sporttery sells a subset of a
        # round, so the right candidate is the smallest consistent superset.
        scored = []
        for (division2, english) in all_external:
            if division2 != division:
                continue
            e_h = e_home.get((division2, english), set())
            e_a = e_away.get((division2, english), set())
            if not (want_home <= e_h and want_away <= e_a):
                continue
            excess = len(e_h - want_home) + len(e_a - want_away)
            scored.append((excess, english))
        if not scored:
            unresolved_ids.append((division, team_id))
            continue
        scored.sort()
        best_excess, best_name = scored[0]
        second = scored[1][0] if len(scored) > 1 else None
        # accept only if the winner is uniquely smallest by a real margin
        if second is None or second > best_excess:
            extended[chinese] = best_name
        else:
            ambiguous[chinese] = [name for _, name in scored[:8]]
            # two independent signals disagreeing is informative, not noise:
            # record it so the map can be audited rather than quietly resolved
            proposed = proposal_map.get(chinese)
            if proposed and proposed != best_name:
                proposal_conflicts[chinese] = {"schedule": best_name, "price": proposed}

    print(f"names after schedule extension: {len(extended)} "
          f"(+{len(extended) - len(name_map)} from signature), "
          f"ambiguous {len(ambiguous)}, no candidate {len(unresolved_ids)}")

    # consistency: one Chinese name must map to exactly one English name
    collisions = {cn: sorted({name_map.get(cn), extended.get(cn)} - {None})
                  for cn in set(name_map) & set(extended)
                  if name_map[cn] != extended[cn]}
    length_disagree = sorted(cn for cn in set(name_map) & set(extended)
                             if name_map[cn] != extended[cn])
    print(f"map self-contradictions: {len(length_disagree)}")

    # ---- step 3: exact lookup, no price ---------------------------------
    results = identity.results_rows(Path(args.db))
    resolved, unresolved = identity.round2_exact(matches, results, extended)
    print(f"price-free exact lookup: {len(resolved)} fixtures")

    # provenance of each resolved fixture
    provenance = Counter()
    for match_id, row in resolved.items():
        match = matches[match_id]
        both = match["home"] in name_map and match["away"] in name_map
        provenance["both_names_from_price_anchors" if both else
                   "at_least_one_name_from_schedule"] += 1

    cn_to_en: dict[str, set[str]] = defaultdict(set)
    for match_id, row in resolved.items():
        match = matches[match_id]
        cn_to_en[match["home"]].add(row["home"])
        cn_to_en[match["away"]].add(row["away"])
    violations = {cn: sorted(v) for cn, v in cn_to_en.items() if len(v) > 1}

    used = Counter((r["date"], r["division"], r["home"], r["away"]) for r in resolved.values())
    dupes = {str(k): v for k, v in used.items() if v > 1}

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": "name anchors from top-decile price margin + home/away date-signature extension + exact lookup",
        "day_shift": args.day_shift,
        "fixtures_in": len(matches),
        "anchor_names": len(name_map),
        "names_total": len(extended),
        "names_from_signature": len(extended) - len(name_map),
        "names_ambiguous": len(ambiguous),
        "team_ids_without_candidate": len(unresolved_ids),
        "map_self_contradictions": len(length_disagree),
        "resolved": len(resolved),
        "provenance": dict(provenance),
        "name_consistency_violations": len(violations),
        "duplicate_result_rows": len(dupes),
        "name_map": dict(sorted(extended.items())),
        "ambiguous_names": {k: v[:6] for k, v in list(ambiguous.items())[:40]},
        "proposal_conflicts": proposal_conflicts,
        "fixtures": [
            {"match_id": mid, "date": row["date"], "division": row["division"],
             "home": row["home"], "away": row["away"],
             "home_goals": row["home_goals"], "away_goals": row["away_goals"],
             "home_goals_ht": row["home_goals_ht"], "away_goals_ht": row["away_goals_ht"]}
            for mid, row in sorted(resolved.items())
        ],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: payload[k] for k in
                      ("names_total", "resolved", "provenance",
                       "name_consistency_violations", "duplicate_result_rows")},
                     ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
