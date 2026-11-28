#!/usr/bin/env python3
"""Build point-in-time feature rows from Sporttery's own odds-update history.

Every quote carries Sporttery's own `updateDate`/`updateTime`, so a quote is
usable at decision time T only when its stamp is <= T. Rows are stored oldest
first, so index -1 is the latest known quote at close.

Decision points are anchored on the *last observed quote* (the closest thing to
official sales cut-off that the archive exposes) minus a fixed offset. That is
deliberately conservative: `sellEndDate`/`sellEndTime` are empty for historical
matches, so anchoring on the fixture's own archived close keeps the decision
strictly inside the observable window.

Features written per (fixture, decision point):
  opening / decision / closing 1X2 and de-vigged probabilities
  absolute and relative drift, drift count, drift direction, drift speed
  margin (overround) at opening and decision
  handicap line at decision and whether it moved

Nothing after the decision stamp is read. `pools_missing` records what was not
available instead of filling it.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sporttery_replay_identity import (  # noqa: E402
    closing_had, devig, fixture_day, load_history,
)

DECISION_OFFSETS_HOURS = (48, 24, 12, 6, 3, 1, 0.5, 0.0)


def quote_at(rows: list[dict], moment: datetime) -> dict | None:
    """Latest quote whose own stamp is <= moment (as-of join, no back-fill)."""
    chosen = None
    for entry in rows:
        stamp = datetime.fromisoformat(entry["at"])
        if stamp <= moment:
            chosen = entry
        else:
            break
    return chosen


def price_tuple(row: dict):
    try:
        price = tuple(float(row[k]) for k in ("h", "d", "a"))
    except (KeyError, TypeError, ValueError):
        return None
    return price if all(1.0 < value < 1000.0 for value in price) else None


def overround(price) -> float | None:
    if not price:
        return None
    return sum(1.0 / value for value in price) - 1.0


def handicap_line(row: dict) -> float | None:
    value = row.get("goalLine")
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build_rows(match: dict, resolved: dict) -> list[dict]:
    rows = match["quotes"].get("HAD")
    if not rows:
        return []
    last_stamp = datetime.fromisoformat(rows[-1]["at"])
    hhad_rows = match["quotes"].get("HHAD") or []
    ttg_rows = match["quotes"].get("TTG") or []
    hafu_rows = match["quotes"].get("HAFU") or []

    out = []
    for offset in DECISION_OFFSETS_HOURS:
        decision = last_stamp - timedelta(hours=offset)
        opening_entry = rows[0]
        decision_entry = quote_at(rows, decision)
        if decision_entry is None:
            out.append({"match_id": match["match_id"], "offset_hours": offset,
                        "status": "no_quote_at_decision"})
            continue

        opening = price_tuple(opening_entry["row"])
        current = price_tuple(decision_entry["row"])
        if opening is None or current is None:
            out.append({"match_id": match["match_id"], "offset_hours": offset,
                        "status": "unusable_price"})
            continue

        # how many recorded updates had happened by decision time
        changes = sum(1 for entry in rows
                      if datetime.fromisoformat(entry["at"]) <= decision)
        prior = [entry for entry in rows
                 if datetime.fromisoformat(entry["at"]) <= decision]

        # total-goals and half/full prices at the same decision instant, so the
        # 高进球/战鹰/半全场 legs can be scored on Sporttery's own pricing rather
        # than an outside approximation. Missing markets stay None, never filled.
        ttg_entry = quote_at(ttg_rows, decision) if ttg_rows else None
        ttg_prices = None
        if ttg_entry:
            ttg_prices = {}
            for bucket in range(8):
                raw = ttg_entry["row"].get(f"s{bucket}")
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = None
                ttg_prices[str(bucket)] = value if value and value > 1.0 else None

        hafu_entry = quote_at(hafu_rows, decision) if hafu_rows else None
        hafu_prices = None
        if hafu_entry:
            hafu_prices = {}
            for key in ("hh", "hd", "ha", "dh", "dd", "da", "ah", "ad", "aa"):
                raw = hafu_entry["row"].get(key)
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = None
                hafu_prices[key] = value if value and value > 1.0 else None

        opening_p = devig(opening)
        current_p = devig(current)
        drift = [c - o for c, o in zip(current_p, opening_p)]
        relative = [d / o if o > 1e-9 else 0.0 for d, o in zip(drift, opening_p)]
        span_hours = (decision - datetime.fromisoformat(rows[0]["at"])).total_seconds() / 3600
        speed = abs(drift[0]) / span_hours if span_hours > 0 else None

        handicap_entry = quote_at(hhad_rows, decision) if hhad_rows else None
        handicap_opening = hhad_rows[0] if hhad_rows else None

        out.append({
            "match_id": match["match_id"],
            "offset_hours": offset,
            "status": "ok",
            "decision_at": decision.isoformat(),
            "last_quote_at": last_stamp.isoformat(),
            "status_open": "ok",
            "opening_price": opening,
            "decision_price": current,
            "opening_prob": opening_p,
            "decision_prob": current_p,
            "drift_home": drift[0],
            "drift_draw": drift[1],
            "drift_away": drift[2],
            "relative_home": relative[0],
            "relative_draw": relative[1],
            "relative_away": relative[2],
            "updates_by_decision": changes,
            "updates_used": len(prior),
            "span_hours": round(span_hours, 2),
            "speed_home": speed,
            "overround_opening": overround(opening),
            "overround_decision": overround(current),
            "handicap_line": handicap_line(handicap_entry["row"]) if handicap_entry else None,
            "handicap_opening": handicap_line(handicap_opening["row"]) if handicap_opening else None,
            "handicap_moved": (handicap_line(handicap_entry["row"]) != handicap_line(handicap_opening["row"])
                               if handicap_entry and handicap_opening else None),
            "pools_missing": [pool for pool in ("HHAD", "TTG", "HAFU", "CRS")
                              if pool not in match["quotes"]],
            "ttg_prices": ttg_prices,
            "hafu_prices": hafu_prices,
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", default="reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl")
    parser.add_argument("--identity", default="reports/research/v3.1_sporttery_replay/identity.json")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/pit_dataset.jsonl")
    args = parser.parse_args(argv)

    matches = load_history(Path(args.raw))
    identity = json.loads(Path(args.identity).read_text(encoding="utf-8"))
    resolved = {row["match_id"]: row for row in identity["resolved"]}
    print(f"fixtures with history: {len(matches)}   resolved: {len(resolved)}")

    rows_out: list[dict] = []
    status_counts: dict[str, int] = {}
    for match_id, resolved_row in sorted(resolved.items()):
        match = matches.get(match_id)
        if not match:
            continue
        for row in build_rows(match, resolved_row):
            rows_out.append(row)
            key = row.get("status", "unknown")
            status_counts[key] = status_counts.get(key, 0) + 1

    ok_rows = [row for row in rows_out if row.get("status") == "ok"]
    print(f"rows: {len(rows_out)}  ok: {len(ok_rows)}  status: {status_counts}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for row in rows_out:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
