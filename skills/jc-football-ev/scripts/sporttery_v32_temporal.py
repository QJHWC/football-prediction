#!/usr/bin/env python3
"""Classify every fixture into A / B / C temporal evidence, and prove the boundary.

The review's third P0 item is that "historical sale-stop time is missing, so no
fixture can demonstrate purchase feasibility at the replay moment". That is correct
and this module makes it explicit instead of implicit.

Definitions used here (and nowhere softened):

  A  **True sale-stop replay.** Needs an official `sellEndDate`/`sellEndTime` for
     that fixture. Verified unobtainable for settled matches, so A is expected to
     be 0 — and if it is 0, no claim about "could have bought at T" is made.
  B  **Pre-match odds replay.** The quote's own timestamp is before kick-off, but
     the exact sale-stop is unknown. Usable for predictive-ability research only.
  C  **Static historical reference.** Only a price with no verifiable timing.
     Never used for strict replay.

Kick-off is derived from the results source (date + time when present). Where the
results source has no kickoff time, the fixture is downgraded to C rather than
assuming a default: an assumed kickoff would make the B/C boundary unfalsifiable.

The output is per-fixture, so any report can quote the exact split it used.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sporttery_replay_identity as identity  # noqa: E402

BEIJING = timezone(timedelta(hours=8))

# Kick-off times in the results feed are **local**. Comparing them to Beijng-time
# quotes without converting would be wrong by one calendar day for every evening
# match, which is exactly the mistake that produced the first draft of this file
# (it classified 798 fixtures as "quote after kick-off"). IANA zones remove the
# guesswork, including DST.
LEAGUE_ZONE = {
    "E0": "Europe/London", "E1": "Europe/London", "E2": "Europe/London",
    "E3": "Europe/London", "SC0": "Europe/London", "SC1": "Europe/London",
    "D1": "Europe/Berlin", "D2": "Europe/Berlin",
    "SP1": "Europe/Madrid", "SP2": "Europe/Madrid",
    "I1": "Europe/Rome", "I2": "Europe/Rome",
    "F1": "Europe/Paris", "F2": "Europe/Paris",
    "N1": "Europe/Amsterdam", "N2": "Europe/Amsterdam",
    "P1": "Europe/Lisbon", "P2": "Europe/Lisbon",
    "B1": "Europe/Brussels",
    "T1": "Europe/Istanbul",
    "G1": "Europe/Athens",
}


def kickoff_to_beijing(local_date: str, kickoff: str, division: str) -> datetime | None:
    """Convert a local kick-off to a Beijing-time instant."""
    from zoneinfo import ZoneInfo

    zone_name = LEAGUE_ZONE.get(division)
    if not zone_name:
        return None
    try:
        hour, minute = (int(x) for x in str(kickoff).split(":")[:2])
        naive = datetime.fromisoformat(f"{local_date}T{hour:02d}:{minute:02d}:00")
    except (TypeError, ValueError):
        return None
    local = naive.replace(tzinfo=ZoneInfo(zone_name))
    return local.astimezone(BEIJING)


def load_extended_kickoffs(db_path: Path) -> dict:
    """(division, date, home, away) -> (kickoff 'HH:MM' or None)"""
    if not db_path.exists():
        return {}
    connection = sqlite3.connect(db_path)
    out = {}
    for division, date, home, away, kickoff in connection.execute(
        "SELECT division, date, home, away, kickoff FROM extended_results"
    ):
        out[(division, date, home, away)] = kickoff or None
    connection.close()
    return out


def load_local_kickoffs(db_path: Path) -> dict:
    if not db_path.exists():
        return {}
    connection = sqlite3.connect(db_path)
    out = {}
    for division, date, home, away, kickoff in connection.execute(
        "SELECT division, date, home, away, kickoff FROM club_matches"
    ):
        out[(division, date, home, away)] = kickoff or None
    connection.close()
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl",
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--extended-db", default="reports/research/v3.2_data_quality/extended_results.sqlite3")
    parser.add_argument("--local-db", default="skills/jc-football-ev/data/research_v3/international.db")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/temporal_evidence.json")
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for source in args.raw:
        path = Path(source)
        if path.exists():
            matches.update(identity.load_history(path))

    payload = json.loads(Path(args.identity).read_text(encoding="utf-8"))
    fixtures = payload.get("fixtures") or []
    print(f"fixtures to classify: {len(fixtures)}")

    kickoffs = load_local_kickoffs(Path(args.local_db))
    kickoffs.update(load_extended_kickoffs(Path(args.extended_db)))
    print(f"kickoff times known: {sum(1 for v in kickoffs.values() if v)} of {len(kickoffs)}")

    counts = Counter()
    rows = []
    for row in fixtures:
        match = matches.get(row["match_id"])
        if not match:
            counts["no_odds_history"] += 1
            continue
        key = (row["division"], row["date"], row["home"], row["away"])
        kickoff = kickoffs.get(key)
        last_quote = None
        for entry in (match["quotes"].get("HAD") or []):
            stamp = datetime.fromisoformat(entry["at"])
            if last_quote is None or stamp > last_quote:
                last_quote = stamp
        if last_quote is None:
            counts["C_no_quote"] += 1
            rows.append({"match_id": row["match_id"], "class": "C",
                         "reason": "no_quote"})
            continue

        # Sporttery stamps are Beijing time; the results date is the local match date.
        # A kickoff time is only usable when present; otherwise downgrade.
        if not kickoff:
            counts["C_no_kickoff_time"] += 1
            rows.append({"match_id": row["match_id"], "class": "C",
                         "reason": "kickoff_time_missing",
                         "last_quote": last_quote.isoformat(),
                         "match_date": row["date"]})
            continue

        try:
            hour, minute = (int(x) for x in kickoff.split(":")[:2])
        except (TypeError, ValueError):
            counts["C_bad_kickoff"] += 1
            rows.append({"match_id": row["match_id"], "class": "C",
                         "reason": "kickoff_unparsable", "kickoff": kickoff})
            continue

        kickoff_bj = kickoff_to_beijing(row["date"], kickoff, row["division"])
        if kickoff_bj is None:
            counts["C_unknown_zone"] += 1
            rows.append({"match_id": row["match_id"], "class": "C",
                         "reason": "league_timezone_unknown", "kickoff": kickoff,
                         "division": row["division"]})
            continue
        last_bj = last_quote.astimezone(BEIJING)
        lead_minutes = (kickoff_bj - last_bj).total_seconds() / 60

        if lead_minutes >= 0:
            counts["B"] += 1
            rows.append({
                "match_id": row["match_id"], "class": "B",
                "reason": "last_quote_before_kickoff",
                "last_quote": last_bj.isoformat(),
                "kickoff_bj": kickoff_bj.isoformat(),
                "lead_minutes": round(lead_minutes, 1),
            })
        else:
            counts["C_quote_after_kickoff"] += 1
            rows.append({
                "match_id": row["match_id"], "class": "C",
                "reason": "last_quote_after_kickoff",
                "last_quote": last_bj.isoformat(),
                "kickoff_bj": kickoff_bj.isoformat(),
                "lead_minutes": round(lead_minutes, 1),
            })

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "definitions": {
            "A": "official sellEnd present; verified unobtainable for settled fixtures",
            "B": "own-timestamp quote strictly before kick-off; sale-stop unknown",
            "C": "timing unverifiable; excluded from strict replay",
        },
        "class_A_count": counts.get("A", 0),
        "class_B_count": counts.get("B", 0),
        "class_C_count": sum(v for k, v in counts.items() if k.startswith("C")),
        "counts": dict(counts),
        "class_C_reasons": {k: v for k, v in counts.items() if k.startswith("C")},
        "statement": ("Class A is 0 by construction: Sporttery returns empty "
                      "sellEndDate/sellEndTime for settled matches. No report in this "
                      "study may claim a fixture was purchasable at the replay moment; "
                      "B-class results measure predictive ability only."),
        "rows": rows,
    }
    if counts.get("B"):
        leads = sorted(r["lead_minutes"] for r in rows if r["class"] == "B")
        report["B_lead_minutes"] = {
            "n": len(leads), "min": leads[0],
            "median": leads[len(leads) // 2], "max": leads[-1],
        }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in
                      ("class_A_count", "class_B_count", "class_C_count",
                       "class_C_reasons")}, ensure_ascii=False, indent=2))
    if report.get("B_lead_minutes"):
        print("B lead time:", json.dumps(report["B_lead_minutes"], ensure_ascii=False))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
