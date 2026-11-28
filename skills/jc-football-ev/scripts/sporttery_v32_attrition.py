#!/usr/bin/env python3
"""V3.2 sample attrition funnel: 6,600 fixtures -> final labelled sample.

The V3.1 report published only the counts that survived each stage, so the
6,600 -> 1,500 loss was not auditable and the reasons were not mutually
exclusive. This script rebuilds the funnel with **one reason per fixture**, in a
fixed precedence order, so the column sums exactly to the input.

Precedence (first match wins, later stages never re-count an already-dropped row):

  1. not_in_league_whitelist   league has no results source at all
  2. no_had_close              no usable 1X2 close (only other pools archived)
  3. no_team_ids               Sporttery response lacks stable team ids
  4. no_result_same_day        no results row for that division+date
  5. ambiguous_margin          two candidates within the margin in round 1
  6. no_row_within_tolerance   no candidate close enough in round 1
  7. name_unmapped             round-2 name missing (insufficient votes)
  8. name_ok_but_price_disagreed  round 2 found a row round 1 rejected
  9. no_exact_fixture_that_day round 2 found no exact dictionary hit
 10. kept

Also emits a per-league breakdown so "which leagues were excluded" is visible
rather than asserted.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sporttery_replay_identity as identity  # noqa: E402


def build_funnel(matches: dict[int, dict], results: list[dict]) -> dict:
    by_div_date: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in results:
        if row.get("division") and row.get("date"):
            by_div_date[(row["division"], row["date"])].append(row)

    groups = identity.round1_groups(matches)
    pairs, round1_unresolved = identity.round1_assign(groups, by_div_date)
    mapping, rejected = identity.derive_name_map(pairs)
    round2_resolved, round2_unresolved = identity.round2_exact(matches, results, mapping)

    round1_ids = {match["match_id"] for match, _, _ in pairs}
    round2_ids = set(round2_resolved)
    final_ids = round1_ids & round2_ids

    reason: dict[int, str] = {}
    league_of: dict[int, str] = {}

    for match_id, match in matches.items():
        league_of[match_id] = match.get("league") or "?"

    # stage 1: not in whitelist
    for match_id, match in matches.items():
        if not identity.LEAGUE_TO_DIVISION.get(match.get("league")):
            reason[match_id] = "not_in_league_whitelist"

    # stage 2: no usable HAD close
    for match_id, match in matches.items():
        if match_id in reason:
            continue
        if identity.closing_had(match) is None:
            reason[match_id] = "no_had_close"

    # stage 3: no team ids
    for match_id, match in matches.items():
        if match_id in reason:
            continue
        if not match.get("home_id") or not match.get("away_id"):
            reason[match_id] = "no_team_ids"

    # stage 4: no results row for that division+date
    for match_id, match in matches.items():
        if match_id in reason:
            continue
        division = identity.LEAGUE_TO_DIVISION.get(match.get("league"))
        day = identity.fixture_day(match)
        if not day or not by_div_date.get((division, day)):
            reason[match_id] = "no_result_same_day"

    # stages 5-6: round 1 rejections
    for match_id, code in round1_unresolved.items():
        if match_id in reason:
            continue
        if code == "ambiguous_margin":
            reason[match_id] = "ambiguous_margin"
        elif code == "no_result_same_day":
            reason[match_id] = "no_result_same_day"
        else:
            reason[match_id] = "no_row_within_tolerance"

    # stages 7-9: round 2 outcomes.
    # Direction matters and the two sets are NOT interchangeable:
    #   round2_only  = round 2 found a row that round 1's price pairing rejected.
    #                  These are the 498 fixtures V3.1 counted as
    #                  "name_ok_but_price_disagreed". They are the ones where the
    #                  odds were doing the excluding, which is precisely the
    #                  circularity the review flagged, so they get their own label
    #                  and are never merged into "no match".
    #   round1_only  = round 1 accepted a price pairing but the exact name lookup
    #                  failed, i.e. the name evidence was too thin.
    round2_only = round2_ids - round1_ids
    round1_only = round1_ids - round2_ids

    for match_id in round2_ids:
        if match_id in reason:
            continue
        if match_id in round2_only:
            reason[match_id] = "price_disagreed_round1_rejected"

    for match_id in round1_only:
        if match_id in reason:
            continue
        code = round2_unresolved.get(match_id)
        reason[match_id] = "name_unmapped" if code == "name_unmapped" \
            else "no_exact_fixture_that_day"

    for match_id in final_ids:
        reason[match_id] = "kept"

    # the 498 fixtures V3.1 labelled "name_ok_but_price_disagreed" need their own
    # accounting. Under the strict precedence above, most of them are already
    # consumed by an earlier stage (round 1 had *rejected* their price pairing as
    # ambiguous or out of tolerance, which is exactly why odds were doing the
    # excluding). Forcing them into one bucket would hide that, so the set is
    # reported separately from the funnel and cross-tabulated against it.
    price_disagreed = sorted(round2_only)
    price_disagreed_composition = Counter(reason.get(mid, "unclassified")
                                          for mid in price_disagreed)

    # anything still unclassified must be reported, not silently absorbed
    unclassified = [mid for mid in matches if mid not in reason]

    counts = Counter(reason.values())
    total = len(matches)
    classified = sum(counts.values())

    by_league: dict[str, Counter] = defaultdict(Counter)
    for match_id, why in reason.items():
        by_league[league_of[match_id]][why] += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input_fixtures": total,
        "classified": classified,
        "unclassified": len(unclassified),
        "counts": dict(counts),
        "rule": ("exactly one reason per fixture, applied in the documented precedence order; "
                 "the counts therefore sum to input_fixtures and may not be added twice"),
        "stages": [
            {"stage": 1, "reason": "not_in_league_whitelist",
             "definition": "league has no results source in LEAGUE_TO_DIVISION"},
            {"stage": 2, "reason": "no_had_close",
             "definition": "odds history exists but no usable 1X2 close price"},
            {"stage": 3, "reason": "no_team_ids",
             "definition": "Sporttery payload lacks homeTeamId/awayTeamId"},
            {"stage": 4, "reason": "no_result_same_day",
             "definition": "results feed has no row for that division on that date"},
            {"stage": 5, "reason": "ambiguous_margin",
             "definition": "two results rows within the 0.02 margin of the fixture"},
            {"stage": 6, "reason": "no_row_within_tolerance",
             "definition": "no results row within the 0.10 de-vigged L1 tolerance"},
            {"stage": 7, "reason": "name_unmapped",
             "definition": "Chinese name did not reach 3 votes at 90% agreement"},
            {"stage": 8, "reason": "name_ok_but_price_disagreed",
             "definition": "round 2 exact lookup and round 1 price pairing disagree"},
            {"stage": 9, "reason": "no_exact_fixture_that_day",
             "definition": "round 2 exact lookup found no (division, date, home, away) row"},
            {"stage": 10, "reason": "kept",
             "definition": "passed both rounds; enters the labelled sample"},
        ],
        "by_league": {league: dict(counter) for league, counter in
                      sorted(by_league.items(), key=lambda kv: -sum(kv[1].values()))},
        "price_disagreed_set": {
            "size": len(price_disagreed),
            "meaning": ("round 2 (independent name evidence) found a results row for "
                        "these fixtures, but round 1 (price assignment) had rejected it. "
                        "In V3.1 these were counted as name_ok_but_price_disagreed and "
                        "excluded. This is the set where odds decided membership."),
            "funnel_composition": dict(price_disagreed_composition),
            "match_ids_sample": price_disagreed[:20],
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", default="reports/research/v3.2_data_quality/odds_history/raw_history.jsonl")
    parser.add_argument("--extra-raw", nargs="*", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl"])
    parser.add_argument("--db", default="skills/jc-football-ev/data/research_v3/international.db")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/sample_attrition.json")
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for path in [args.extra_raw, args.raw]:
        for source in ([path] if isinstance(path, str) else path):
            p = Path(source)
            if not p.exists():
                print(f"skip missing {p}")
                continue
            got = identity.load_history(p)
            new = {k: v for k, v in got.items() if k not in matches}
            matches.update(got)
            print(f"{p}: {len(got)} fixtures ({len(new)} new)")

    results = identity.results_rows(Path(args.db))
    print(f"total fixtures: {len(matches)}   results rows: {len(results)}")

    funnel = build_funnel(matches, results)
    print(json.dumps({k: funnel[k] for k in
                      ("input_fixtures", "classified", "unclassified", "counts")},
                     ensure_ascii=False, indent=2))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(funnel, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
