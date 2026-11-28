#!/usr/bin/env python3
"""Point-in-time dataset with a hard kick-off guard.

V3.1 anchored each fixture's decision clock on its **last archived quote** and then
subtracted the offset. That is safe only if the last quote is genuinely pre-match.
It is not: 217 of 1,079 resolvable fixtures carry their final archived update
*after* kick-off (Sporttery keeps writing updates past the whistle), and 110 of
V3.1's 1,500 offset-0 rows were therefore anchored on a post-kick-off price — a
7.3% look-ahead leak that inflates measured skill.

This builder fixes it structurally:

  1. Resolve the kick-off instant in Beijing time from the results source, using an
     IANA zone per league (not a guessed offset).
  2. **Discard every quote stamped at or after kick-off** before doing anything
     else. They are not usable pre-match evidence under any reading.
  3. Anchor the decision clock on the last *surviving* quote.
  4. Emit `pre_match_quotes` so the loss is visible per fixture.

A fixture with no surviving quote is emitted with status
`no_pre_kickoff_quote` instead of silently borrowing the close.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sporttery_replay_identity as identity  # noqa: E402

BEIJING = timezone(timedelta(hours=8))

LEAGUE_ZONE = {
    "E0": "Europe/London", "E1": "Europe/London", "E2": "Europe/London",
    "E3": "Europe/London", "SC0": "Europe/London", "SC1": "Europe/London",
    "D1": "Europe/Berlin", "D2": "Europe/Berlin",
    "SP1": "Europe/Madrid", "SP2": "Europe/Madrid",
    "I1": "Europe/Rome", "I2": "Europe/Rome",
    "F1": "Europe/Paris", "F2": "Europe/Paris",
    "N1": "Europe/Amsterdam", "N2": "Europe/Amsterdam",
    "P1": "Europe/Lisbon", "P2": "Europe/Lisbon",
    "B1": "Europe/Brussels", "T1": "Europe/Istanbul", "G1": "Europe/Athens",
}

DECISION_OFFSETS_HOURS = (48, 24, 12, 6, 3, 1, 0.5, 0.0)


def kickoff_beijing(local_date: str, kickoff: str, division: str):
    zone = LEAGUE_ZONE.get(division)
    if not zone or not kickoff:
        return None
    try:
        hour, minute = (int(x) for x in str(kickoff).split(":")[:2])
        naive = datetime.fromisoformat(f"{local_date}T{hour:02d}:{minute:02d}:00")
    except (TypeError, ValueError):
        return None
    return naive.replace(tzinfo=ZoneInfo(zone)).astimezone(BEIJING)


def price_tuple(row):
    try:
        price = tuple(float(row[k]) for k in ("h", "d", "a"))
    except (KeyError, TypeError, ValueError):
        return None
    return price if all(1.0 < v < 1000.0 for v in price) else None


def devig(prices):
    inv = [1.0 / p for p in prices]
    total = sum(inv)
    return tuple(v / total for v in inv)


def overround(prices):
    return sum(1.0 / p for p in prices) - 1.0 if prices else None


def quote_at(rows, moment):
    chosen = None
    for entry in rows:
        stamp = datetime.fromisoformat(entry["at"])
        if stamp <= moment:
            chosen = entry
        else:
            break
    return chosen


def handicap_at(rows, moment):
    entry = quote_at(rows, moment) if rows else None
    if not entry:
        return None
    value = entry["row"].get("goalLine")
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build(match: dict, resolved: dict, kickoff):
    """Emit one row per decision offset, using only pre-kick-off quotes."""
    had_all = match["quotes"].get("HAD") or []
    # 2. hard guard: drop anything at or after kick-off
    had = [e for e in had_all if datetime.fromisoformat(e["at"]) < kickoff]
    dropped = len(had_all) - len(had)
    if not had:
        return [{"match_id": match["match_id"], "status": "no_pre_kickoff_quote",
                 "dropped_post_kickoff": dropped}]

    hhad = [e for e in (match["quotes"].get("HHAD") or [])
            if datetime.fromisoformat(e["at"]) < kickoff]
    ttg_rows = [e for e in (match["quotes"].get("TTG") or [])
                if datetime.fromisoformat(e["at"]) < kickoff]
    hafu_rows = [e for e in (match["quotes"].get("HAFU") or [])
                 if datetime.fromisoformat(e["at"]) < kickoff]

    anchor = datetime.fromisoformat(had[-1]["at"])
    opening_entry = had[0]
    opening = price_tuple(opening_entry["row"])
    if opening is None:
        return [{"match_id": match["match_id"], "status": "unusable_opening_price",
                 "dropped_post_kickoff": dropped}]

    out = []
    for offset in DECISION_OFFSETS_HOURS:
        decision = anchor - timedelta(hours=offset)
        entry = quote_at(had, decision)
        if entry is None:
            out.append({"match_id": match["match_id"], "offset_hours": offset,
                        "status": "no_quote_at_decision",
                        "dropped_post_kickoff": dropped})
            continue
        current = price_tuple(entry["row"])
        if current is None:
            out.append({"match_id": match["match_id"], "offset_hours": offset,
                        "status": "unusable_decision_price",
                        "dropped_post_kickoff": dropped})
            continue

        used = [e for e in had if datetime.fromisoformat(e["at"]) <= decision]
        opening_p = devig(opening)
        current_p = devig(current)
        drift = [c - o for c, o in zip(current_p, opening_p)]
        span_hours = (decision - datetime.fromisoformat(had[0]["at"])).total_seconds() / 3600

        ttg_entry = quote_at(ttg_rows, decision) if ttg_rows else None
        ttg_prices = None
        if ttg_entry:
            ttg_prices = {}
            for bucket in range(8):
                raw = ttg_entry["row"].get(f"s{bucket}")
                try:
                    v = float(raw)
                except (TypeError, ValueError):
                    v = None
                ttg_prices[str(bucket)] = v if v and v > 1.0 else None

        hafu_entry = quote_at(hafu_rows, decision) if hafu_rows else None
        hafu_prices = None
        if hafu_entry:
            hafu_prices = {}
            for key in ("hh", "hd", "ha", "dh", "dd", "da", "ah", "ad", "aa"):
                raw = hafu_entry["row"].get(key)
                try:
                    v = float(raw)
                except (TypeError, ValueError):
                    v = None
                hafu_prices[key] = v if v and v > 1.0 else None

        hcap = handicap_at(hhad, decision)
        hcap_open = None
        if hhad:
            value = hhad[0]["row"].get("goalLine")
            if value not in (None, ""):
                try:
                    hcap_open = float(value)
                except (TypeError, ValueError):
                    hcap_open = None

        out.append({
            "match_id": match["match_id"],
            "offset_hours": offset,
            "status": "ok",
            "decision_at": decision.isoformat(),
            "anchor_quote_at": anchor.isoformat(),
            "kickoff_beijing": kickoff.isoformat(),
            "lead_to_kickoff_minutes": round(
                (kickoff - decision).total_seconds() / 60, 1),
            "opening_price": list(opening),
            "decision_price": list(current),
            "opening_prob": list(opening_p),
            "decision_prob": list(current_p),
            "drift_home": drift[0],
            "drift_draw": drift[1],
            "drift_away": drift[2],
            "relative_home": drift[0] / opening_p[0] if opening_p[0] else 0.0,
            "relative_draw": drift[1] / opening_p[1] if opening_p[1] else 0.0,
            "relative_away": drift[2] / opening_p[2] if opening_p[2] else 0.0,
            "updates_by_decision": len(used),
            "span_hours": round(span_hours, 2),
            "overround_opening": overround(opening),
            "overround_decision": overround(current),
            "handicap_line": hcap,
            "handicap_opening": hcap_open,
            "handicap_moved": (hcap != hcap_open) if (hcap is not None and hcap_open is not None) else None,
            "ttg_prices": ttg_prices,
            "hafu_prices": hafu_prices,
            "pre_match_quotes": len(had),
            "dropped_post_kickoff": dropped,
            "home_goals": resolved["home_goals"],
            "away_goals": resolved["away_goals"],
            "home_goals_ht": resolved["home_goals_ht"],
            "away_goals_ht": resolved["away_goals_ht"],
            "result": ("H" if resolved["home_goals"] > resolved["away_goals"]
                       else "A" if resolved["home_goals"] < resolved["away_goals"] else "D"),
            "division": resolved["division"],
            "date": resolved["date"],
            "league": match["league"],
        })
    return out


def load_kickoffs(paths):
    import sqlite3
    out = {}
    for path in paths:
        p = Path(path)
        if not p.exists():
            continue
        connection = sqlite3.connect(p)
        table = "extended_results" if "extended" in p.name else "club_matches"
        try:
            for division, date, home, away, kickoff in connection.execute(
                f"SELECT division, date, home, away, kickoff FROM {table}"
            ):
                out[(division, date, home, away)] = kickoff or None
        except sqlite3.OperationalError:
            pass
        connection.close()
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl",
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--dbs", nargs="+", default=[
        "skills/jc-football-ev/data/research_v3/international.db",
        "reports/research/v3.2_data_quality/extended_results.sqlite3",
    ])
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/pit_dataset_guarded.jsonl")
    parser.add_argument("--summary", default="reports/research/v3.2_data_quality/pit_guard_summary.json")
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for source in args.raw:
        path = Path(source)
        if path.exists():
            matches.update(identity.load_history(path))
    payload = json.loads(Path(args.identity).read_text(encoding="utf-8"))
    # accept either the price-free export ("fixtures") or the V3.1 export ("resolved")
    fixtures = payload.get("fixtures") or payload.get("resolved") or []
    kickoffs = load_kickoffs(args.dbs)

    rows, summary = [], {"fixtures": 0, "built": 0, "no_kickoff": 0,
                         "no_pre_quote": 0, "dropped_post_kickoff_total": 0,
                         "fixtures_with_dropped_quotes": 0}
    for resolved in fixtures:
        match = matches.get(resolved["match_id"])
        if not match:
            continue
        summary["fixtures"] += 1
        division = resolved["division"]
        kick = kickoffs.get((division, resolved["date"], resolved["home"], resolved["away"]))
        kickoff = kickoff_beijing(resolved["date"], kick, division)
        if kickoff is None:
            summary["no_kickoff"] += 1
            continue
        built = build(match, resolved, kickoff)
        if built and built[0].get("status") == "no_pre_kickoff_quote":
            summary["no_pre_quote"] += 1
        dropped = built[0].get("dropped_post_kickoff", 0) if built else 0
        summary["dropped_post_kickoff_total"] += dropped
        if dropped:
            summary["fixtures_with_dropped_quotes"] += 1
        for row in built:
            if row.get("status") == "ok":
                summary["built"] += 1
            rows.append(row)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    status = {}
    for row in rows:
        status[row.get("status", "?")] = status.get(row.get("status", "?"), 0) + 1
    summary["status_counts"] = status
    Path(args.summary).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                  encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
