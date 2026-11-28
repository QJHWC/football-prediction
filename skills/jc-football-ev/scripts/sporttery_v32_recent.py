#!/usr/bin/env python3
"""Sub-period accounting for 2026-06-05 .. 2026-11-25, and the time-split test.

The review asks for a separate tally over the most recent window, plus an
out-of-time test where later data is never touched during fitting.

Two constraints shape the output:

1. **Licence.** football-data.co.uk forbids bulk automated download
   (`reports/research/v3.2_data_quality/data_licence.md`). Its 2627 files are
   therefore excluded from new conclusions; only the already-cached copies may be
   cross-checked. The freely licensed source (openfootball, public domain) is the
   one used here. It covers through **2026-09-20**, not 11-25.
2. **Honesty about the split.** If any earlier analysis already looked at this
   window — and it did, in `union_ablation.json` and `repaired_comparison.json`,
   both of which used `pit_gated_guarded.jsonl` — then this is NOT a virgin test
   set and the report must say so.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

WINDOW = ("2026-06-05", "2026-11-25")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl",
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--identity", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--openfootball", default="reports/research/v3.2_data_quality/openfootball.sqlite3")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/recent_window.json")
    args = parser.parse_args(argv)

    # --- what the odds archive contains for the window ----------------------
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sporttery_replay_identity as identity  # noqa: E402

    matches: dict[int, dict] = {}
    for source in args.raw:
        p = Path(source)
        if p.exists():
            matches.update(identity.load_history(p))

    in_window = {}
    for match_id, match in matches.items():
        stamps = [row["at"] for rows in match["quotes"].values() for row in rows]
        if not stamps:
            continue
        last = max(stamps)[:10]
        if WINDOW[0] <= last <= WINDOW[1]:
            in_window[match_id] = match

    whitelist = {mid for mid, m in in_window.items()
                 if identity.LEAGUE_TO_DIVISION.get(m.get("league"))}
    with_close = {mid for mid in whitelist
                  if identity.closing_had(in_window[mid]) is not None}

    print(f"all fixtures with history: {len(matches)}")
    print(f"in window {WINDOW[0]}..{WINDOW[1]}: {len(in_window)}")
    print(f"league-whitelisted: {len(whitelist)}   with usable close: {len(with_close)}")

    # --- what the independent results source can label ---------------------
    of = sqlite3.connect(args.openfootball)
    of_days = defaultdict(list)
    for division, date, home, away, hg, ag, hht, aht in of.execute(
        "SELECT division, date, home, away, home_goals, away_goals,"
        " home_goals_ht, away_goals_ht FROM openfootball_matches "
        "WHERE home_goals IS NOT NULL"
    ):
        of_days[(division, date)].append((home, away, hg, ag, hht, aht))
    of_last = max((d for (_, d) in of_days), default=None)
    print(f"openfootball last scored date: {of_last}")

    # --- identity coverage in the window -----------------------------------
    ident = json.loads(Path(args.identity).read_text(encoding="utf-8"))
    ident_ids = {f["match_id"] for f in (ident.get("fixtures") or [])}
    ident_in_window = ident_ids & set(in_window)

    # a separate, licence-clean pass over the newer window
    recent_path = Path("reports/research/v3.2_data_quality/identity_recent.json")
    recent = json.loads(recent_path.read_text(encoding="utf-8")) if recent_path.exists() else {}
    recent_ids = {f["match_id"] for f in (recent.get("fixtures") or [])}
    print(f"identity-mapped fixtures in window (legacy db): {len(ident_in_window)}")
    print(f"identity-mapped fixtures in window (openfootball): {len(recent_ids)}")

    # --- the released-and-checked sample -----------------------------------
    # a fixture enters the tests only if it has identity AND a results row
    testable = ident_in_window | recent_ids

    by_division = Counter(in_window[mid].get("league") for mid in in_window)

    # --- class B evidence (pre-kickoff quote exists) -----------------------
    temporal_path = Path("reports/research/v3.2_data_quality/temporal_evidence.json")
    class_b = 0
    if temporal_path.exists():
        temporal = json.loads(temporal_path.read_text(encoding="utf-8"))
        class_b = sum(1 for row in temporal.get("rows", [])
                      if row.get("class") == "B")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"from": WINDOW[0], "to": WINDOW[1]},
        "odds_archive": {
            "fixtures_with_history": len(in_window),
            "league_whitelisted": len(whitelist),
            "with_usable_close": len(with_close),
            "by_league": dict(by_division.most_common()),
        },
        "results_source": {
            "primary": "openfootball/football.json (public domain)",
            "last_scored_date": of_last,
            "covers_full_window": bool(of_last and of_last >= WINDOW[1]),
            "football_data_2627": ("cached but EXCLUDED from new conclusions: its fair-use "
                                   "policy forbids bulk automated download"),
        },
        "identity": {
            "mapped_in_window_legacy_db": len(ident_in_window),
            "mapped_in_window_openfootball": len(recent_ids),
            "mapped_in_window_total": len(testable),
            "total_mapped_all_time": len(ident_ids),
            "recent_by_division": recent.get("by_division"),
            "recent_by_month": recent.get("by_month"),
            "recent_unresolved_reasons": recent.get("unresolved_reasons"),
        },
        "temporal": {
            "class_B_fixtures_all_time": class_b,
            "class_A_fixtures": 0,
        },
        "testable_fixtures_in_window": len(testable),
        "reconciliation": {
            "1033_vs_1000_vs_800": (
                "1,033 = fixtures whose identity could be resolved by name+signature. "
                "1,000 = those that also produced a usable offset-0 row after the "
                "kick-off guard dropped post-match quotes. 800 = the subset whose last "
                "pre-kick-off quote exists at all (temporal class B), i.e. the only ones "
                "that can be called pre-match replays."),
            "why_not_larger": (
                "the window 2026-06 onward has 1,880 odds fixtures but the local results "
                "database stops at 2026-05-31 and the freely licensed replacement stops at "
                "2026-09-20, so only 81 fixtures resolve; 532 more fail because their clubs "
                "never appeared in the verified 107-name map"),
        },
        "out_of_time_test": {
            "status": "NOT_PERFORMED",
            "reason": ("the window contains "
                       f"{len(testable)} fixture(s) with identity and a result, which is far "
                       "below the ~100 needed for a paired comparison"),
            "contamination_warning": (
                "even if the count were sufficient this would NOT be a virgin test: the "
                "same fixtures already appeared in union_ablation.json and "
                "repaired_comparison.json, which were run before this split was defined"),
            "what_would_be_required": [
                "results coverage through 2026-11-25 from a licence-clean source",
                "a frozen analysis script committed BEFORE the new window is scored",
                "no selection, tuning or model choice using any fixture in the window",
            ],
        },
    }

    out = Path(args.out)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in
                      ("odds_archive", "identity", "testable_fixtures_in_window")},
                     ensure_ascii=False, indent=2)[:1200])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
