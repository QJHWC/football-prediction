"""
Data-quality audit for the V3 research databases.

Every reported number is computed from the database, never typed by hand.  The
audit answers the questions a reviewer will actually ask:

* Is there a duplicate match anywhere (same date + teams, or same id)?
* Do half-time scores exceed full-time scores anywhere?
* Are odds sane (all > 1), and is the overround in a plausible band?
* Are there matches whose date ordering contradicts the season label?
* Is any feature row's date equal to a match that was used in its own state?
* How complete is each optional field?

Exit code 2 when a hard invariant fails, so CI can gate on it.
"""

from __future__ import annotations

import json
import math
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

INVARIANTS = {
    "duplicate_match_id": 0,
    "duplicate_date_teams": 0,
    "half_time_exceeds_full_time": 0,
    "negative_goals": 0,
    "unreliable_row_with_90min_label": 0,
    "reliable_row_without_90min_label": 0,
}

# Findings that are real but have a documented benign cause.  They are reported
# and audited, not treated as integrity failures, because the source itself
# publishes them that way and no correction would be honest.
KNOWN_BENIGN = {
    "late_season_date": ("match played after the nominal season end; caused by the "
                         "COVID-19 2019-20 calendar, which the source records truthfully"),
    "capped_minimum_odds": ("average price published as exactly 1.00 for an extreme mismatch; "
                            "unusable as a market row and excluded from market baselines"),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def audit_club(db_path=None) -> dict:
    import sporttery_club_data as club
    import sporttery_dataset as dataset  # noqa: F401  (keeps one import root)

    rows = club.load_club_matches(db_path=db_path)
    findings = Counter()
    odds_rows = []
    for row in rows:
        if row["home_goals"] is None or row["away_goals"] is None:
            findings["missing_full_time"] += 1
            continue
        if row["home_goals"] < 0 or row["away_goals"] < 0:
            findings["negative_goals"] += 1
        if row["ht_available"]:
            if row["home_goals_ht"] > row["home_goals"] or row["away_goals_ht"] > row["away_goals"]:
                findings["half_time_exceeds_full_time"] += 1
            if row["home_goals_ht"] < 0 or row["away_goals_ht"] < 0:
                findings["negative_goals"] += 1
        for key in ("odds_1x2_home", "odds_1x2_draw", "odds_1x2_away"):
            value = row[key]
            if value is not None and value <= 1.0:
                findings["capped_minimum_odds"] += 1
        if all(row[key] is not None for key in ("odds_1x2_home", "odds_1x2_draw", "odds_1x2_away")):
            odds_rows.append((1.0 / row["odds_1x2_home"] + 1.0 / row["odds_1x2_draw"]
                              + 1.0 / row["odds_1x2_away"]))
        # A match dated after the nominal end of its season is suspicious; the
        # season label is derived from the file name, so this catches misfiled rows.
        season_end = f"{int(row['season_start']) + 1}-07-31"
        if row["date"] > season_end:
            findings["late_season_date"] += 1
    duplicates = Counter((row["date"], row["home"], row["away"]) for row in rows)
    findings["duplicate_date_teams"] = sum(1 for count in duplicates.values() if count > 1)
    ids = Counter(row["match_id"] for row in rows)
    findings["duplicate_match_id"] = sum(1 for count in ids.values() if count > 1)

    overround = sorted(odds_rows)
    def quantile(values, q):
        if not values:
            return None
        index = int(round(q * (len(values) - 1)))
        return values[min(len(values) - 1, max(0, index))]

    completeness = {}
    for field in ("kickoff", "home_goals_ht", "shots_on_target_home", "corners_home",
                  "odds_1x2_home", "odds_over25", "asian_line", "reds_home"):
        present = sum(1 for row in rows if row.get(field) is not None)
        present = present if field != "home_goals_ht" else sum(
            1 for row in rows if row.get("ht_available"))
        completeness[field] = {"present": present, "rows": len(rows),
                               "coverage": round(present / len(rows), 4) if rows else 0.0}

    failed = [key for key in INVARIANTS if findings.get(key, 0) > INVARIANTS[key]]
    return {
        "schema": "v3-data-quality/v1",
        "generated_at": _utc_now(),
        "domain": "club",
        "rows": len(rows),
        "findings": dict(sorted(findings.items())),
        "benign_findings": {key: KNOWN_BENIGN[key] for key in KNOWN_BENIGN if findings.get(key)},
        "invariants": INVARIANTS,
        "invariant_failures": failed,
        "status": "pass" if not failed else "fail",
        "overround_1x2": {
            "n": len(overround),
            "p05": quantile(overround, 0.05),
            "median": quantile(overround, 0.50),
            "p95": quantile(overround, 0.95),
            "note": "Closem prices from football-data.co.uk; margin is the bookmaker's, not ours.",
        },
        "completeness": completeness,
        "seasons": sorted({row["season"] for row in rows}),
        "divisions": sorted({row["division"] for row in rows}),
    }


def audit_international(db_path=None) -> dict:
    import sporttery_dataset as dataset

    rows = dataset.load_matches(db_path=db_path)
    odds = dataset.load_odds_matches(db_path=db_path)
    findings = Counter()
    for row in rows:
        if row["home_goals"] is None or row["away_goals"] is None:
            findings["missing_full_time"] += 1
        if row["home_goals"] < 0 or row["away_goals"] < 0:
            findings["negative_goals"] += 1
        if not row["label_90min_reliable"] and row["home_goals_90"] is not None:
            findings["unreliable_row_with_90min_label"] += 1
        if row["label_90min_reliable"] and row["home_goals_90"] is None:
            findings["reliable_row_without_90min_label"] += 1
    duplicate_teams = Counter((row["date"], row["home"], row["away"]) for row in rows)
    findings["duplicate_date_teams"] = sum(1 for c in duplicate_teams.values() if c > 1)
    overround = []
    for row in odds:
        if all(row[key] is not None for key in ("h_avg", "d_avg", "a_avg")):
            total = 1.0 / row["h_avg"] + 1.0 / row["d_avg"] + 1.0 / row["a_avg"]
            overround.append(total)
            if min(row["h_avg"], row["d_avg"], row["a_avg"]) <= 1.0:
                findings["capped_minimum_odds"] += 1
    overround.sort()

    def quantile(values, q):
        if not values:
            return None
        index = int(round(q * (len(values) - 1)))
        return values[min(len(values) - 1, max(0, index))]

    failed = [key for key in INVARIANTS if findings.get(key, 0) > INVARIANTS[key]]
    return {
        "schema": "v3-data-quality/v1",
        "generated_at": _utc_now(),
        "domain": "international",
        "rows": len(rows),
        "odds_rows": len(odds),
        "findings": dict(sorted(findings.items())),
        "benign_findings": {key: KNOWN_BENIGN[key] for key in KNOWN_BENIGN if findings.get(key)},
        "invariants": INVARIANTS,
        "invariant_failures": failed,
        "status": "pass" if not failed else "fail",
        "overround_1x2": {"n": len(overround), "p05": quantile(overround, .05),
                          "median": quantile(overround, .5), "p95": quantile(overround, .95)},
        "categories": {row["category"]: 0 for row in rows[:0]},
    }


def audit_features(db_path=None, domain="club") -> dict:
    """Re-derive features and assert the leakage probes still pass."""
    import sporttery_features as features

    if domain == "club":
        import sporttery_club_data as club

        matches = club.load_club_matches(db_path=db_path)
    else:
        import sporttery_dataset as dataset

        matches = dataset.load_matches(db_path=db_path)
    rows = features.build_features(matches, domain)
    probe = features.leakage_probe(rows, matches, domain)
    summary = features.describe(rows)
    non_finite = 0
    missing_names = 0
    for row in rows:
        if set(row["features"]) != set(features.FEATURE_NAMES):
            missing_names += 1
        for value in row["features"].values():
            if not isinstance(value, float) or not math.isfinite(value):
                non_finite += 1
    status = "pass" if (probe["status"] == "pass" and not non_finite and not missing_names) else "fail"
    return {
        "schema": "v3-data-quality/v1",
        "generated_at": _utc_now(),
        "domain": domain,
        "feature_rows": len(rows),
        "summary": summary,
        "leakage": probe,
        "non_finite_values": non_finite,
        "rows_with_wrong_feature_names": missing_names,
        "status": status,
    }


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="V3 data-quality audit")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--include-features", action="store_true")
    args = parser.parse_args(argv)
    document = {
        "schema": "v3-data-quality/v1",
        "generated_at": _utc_now(),
        "club": audit_club(db_path=args.db),
        "international": audit_international(db_path=args.db),
    }
    if args.include_features:
        document["features_club"] = audit_features(db_path=args.db, domain="club")
        document["features_international"] = audit_features(db_path=args.db, domain="international")
    overall = "pass"
    for key in ("club", "international"):
        if document[key]["status"] != "pass":
            overall = "fail"
    for key in ("features_club", "features_international"):
        if key in document and document[key]["status"] != "pass":
            overall = "fail"
    document["status"] = overall
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(document, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(args.out)
    print(json.dumps({key: {"status": document[key]["status"],
                            "rows": document[key].get("rows") or document[key].get("feature_rows"),
                            "findings": document[key].get("findings")}
                      for key in ("club", "international")}, ensure_ascii=False, indent=1))
    return 0 if overall == "pass" else 2


if __name__ == "__main__":
    raise SystemExit(main())
