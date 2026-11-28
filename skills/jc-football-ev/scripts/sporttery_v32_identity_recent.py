#!/usr/bin/env python3
"""Extend identity resolution into the 2026-06.. window using a licence-clean source.

Why a separate script: `sporttery_replay_identity.py` reads the local
`research_v3` database, which stops at 2026-05-31. Extending it in place would
change V3.1/V3.2 numbers that are already reported. This one is additive and reads
only **openfootball (public domain)**, so the licensing change is contained.

The method is the same price-free approach used in V3.2:

  1. Chinese -> English short names come from the already-verified 107-name map.
  2. English short -> openfootball full names use the token-compatibility rules
     validated in `identity_verification.json` (158 fixtures, 0 mismatches).
  3. Fixtures are then matched by exact (division, date, home, away) lookup.

No odds value is read at any point. A fixture whose team names are not reachable
through steps 1-2 stays unmapped, and that is reported as a count, not a guess.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sporttery_replay_identity as identity  # noqa: E402
from sporttery_v32_verify_map import compatible  # noqa: E402

WINDOW = ("2026-06-05", "2026-11-25")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--name-map", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--openfootball", default="reports/research/v3.2_data_quality/openfootball.sqlite3")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/identity_recent.json")
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for source in args.raw:
        p = Path(source)
        if p.exists():
            matches.update(identity.load_history(p))
    window = {}
    for match_id, match in matches.items():
        stamps = [row["at"] for rows in match["quotes"].values() for row in rows]
        if stamps and WINDOW[0] <= max(stamps)[:10] <= WINDOW[1]:
            window[match_id] = match
    print(f"odds fixtures in window: {len(window)}")

    name_map = dict(json.loads(Path(args.name_map).read_text(encoding="utf-8")).get("name_map") or {})
    print(f"verified name map: {len(name_map)}")

    # openfootball results, indexed by (division, date) with full names
    of = sqlite3.connect(args.openfootball)
    by_day: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    for division, date, home, away, hg, ag, hht, aht in of.execute(
        "SELECT division, date, home, away, home_goals, away_goals,"
        " home_goals_ht, away_goals_ht FROM openfootball_matches WHERE home_goals IS NOT NULL"
    ):
        by_day[(division, date)].append((home, away, hg, ag, hht, aht))
    print(f"openfootball scored league-days: {len(by_day)}")

    resolved, unresolved = {}, {}
    name_bridge_cache: dict[str, str] = {}

    def to_openfootball(short: str, candidates: set[str]) -> str | None:
        """Resolve one football-data short name against a day's openfootball names."""
        if short in name_bridge_cache:
            return name_bridge_cache[short]
        hits = [name for name in candidates if compatible(short, name)]
        if len(hits) == 1:
            name_bridge_cache[short] = hits[0]
            return hits[0]
        return None

    for match_id, match in window.items():
        division = identity.LEAGUE_TO_DIVISION.get(match.get("league"))
        day = identity.fixture_day(match)
        if not division or not day:
            unresolved[match_id] = "league_not_whitelisted"
            continue
        home_short = name_map.get(match["home"])
        away_short = name_map.get(match["away"])
        if not home_short or not away_short:
            unresolved[match_id] = "team_name_not_in_verified_map"
            continue
        rows = by_day.get((division, day), [])
        if not rows:
            unresolved[match_id] = "no_result_for_division_and_date"
            continue
        all_names = {name for (h, a, *_rest) in rows for name in (h, a)}
        home_full = to_openfootball(home_short, all_names)
        away_full = to_openfootball(away_short, all_names)
        if not home_full or not away_full:
            unresolved[match_id] = "full_name_bridge_failed"
            continue
        hit = next(((h, a, hg, ag, hht, aht) for (h, a, hg, ag, hht, aht) in rows
                    if h == home_full and a == away_full), None)
        if hit is None:
            unresolved[match_id] = "no_exact_fixture_that_day"
            continue
        resolved[match_id] = {
            "match_id": match_id, "date": day, "division": division,
            "home": match["home"], "away": match["away"],
            "home_en": home_short, "away_en": away_short,
            "home_goals": hit[2], "away_goals": hit[3],
            "home_goals_ht": hit[4], "away_goals_ht": hit[5],
            "league": match.get("league"),
        }

    print(f"resolved: {len(resolved)}   unresolved: {len(unresolved)}")
    print("unresolved reasons:", dict(Counter(unresolved.values()).most_common()))

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"from": WINDOW[0], "to": WINDOW[1]},
        "results_source": "openfootball/football.json (public domain)",
        "identity_method": ("verified Chinese->English map, then token-compatible bridge to "
                            "openfootball full names, then exact lookup; no price read"),
        "odds_fixtures_in_window": len(window),
        "resolved": len(resolved),
        "unresolved": len(unresolved),
        "unresolved_reasons": dict(Counter(unresolved.values()).most_common()),
        "by_division": dict(Counter(r["division"] for r in resolved.values()).most_common()),
        "by_month": dict(sorted(Counter(r["date"][:7] for r in resolved.values()).items())),
        "fixtures": sorted(resolved.values(), key=lambda r: (r["date"], r["match_id"])),
    }
    out = Path(args.out)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("resolved", "by_division", "by_month")},
                     ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
