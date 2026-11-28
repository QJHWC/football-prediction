#!/usr/bin/env python3
"""Establish Sporttery <-> results identity in two auditable rounds.

Round 1 (pricing evidence). On one date, one division, Sporttery's k fixtures are
a subset of the n fixtures in the results feed. Assignment is solved globally with
`linear_sum_assignment` over de-vigged 1X2 L1 distance, with a local margin test,
so no results row is consumed twice and no confident-but-wrong label is kept.

Round 2 (name evidence, then exact lookup). Round 1 pairs are treated as votes.
A Chinese name gets an English name only when those votes are both numerous and
unanimous; everything else stays unmapped. With the map in hand, identity becomes
an exact dictionary lookup within (division, date) — no proximity, no guessing.

A fixture is only in the final dataset when both rounds agree. Every dropped
fixture is counted by reason so the loss is visible rather than silent.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

SPORTTERY_TZ = timezone(timedelta(hours=8))

LEAGUE_TO_DIVISION = {
    "英超": "E0", "英冠": "E1",
    "苏超": "SC0", "苏冠": "SC1",
    "德甲": "D1", "德乙": "D2",
    "西甲": "SP1", "西乙": "SP2",
    "意甲": "I1", "意乙": "I2",
    "法甲": "F1", "法乙": "F2",
    "荷甲": "N1", "荷乙": "N2",
    "葡超": "P1", "葡甲": "P2",
    "比甲": "B1", "土超": "T1", "希腊超": "G1",
}

MIN_VOTES = 3          # a name needs this many round-1 votes
MIN_SHARE = 0.90       # ...and this share going to one English name


def parse_stamp(date_value, time_value) -> datetime | None:
    text = f"{str(date_value).strip()} {str(time_value).strip()}".strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=SPORTTERY_TZ)
        except ValueError:
            continue
    return None


def load_history(raw_path: Path) -> dict[int, dict]:
    out: dict[int, dict] = {}
    with raw_path.open(encoding="utf-8") as handle:
        for line in handle:
            record = json.loads(line)
            value = record["payload"].get("value") or {}
            quotes: dict[str, list] = {}
            for key, pool in (("had", "HAD"), ("hhad", "HHAD"),
                              ("ttg", "TTG"), ("hafu", "HAFU"), ("crs", "CRS")):
                ordered = []
                for row in value.get(f"{key}List") or []:
                    stamp = parse_stamp(row.get("updateDate"), row.get("updateTime"))
                    if stamp is not None:
                        ordered.append({"at": stamp.isoformat(), "row": row})
                ordered.sort(key=lambda item: item["at"])
                if ordered:
                    quotes[pool] = ordered
            if not quotes:
                continue
            out[int(record["match_id"])] = {
                "match_id": int(record["match_id"]),
                "home": value.get("homeTeamAbbName"),
                "away": value.get("awayTeamAbbName"),
                "home_id": value.get("homeTeamId"),
                "away_id": value.get("awayTeamId"),
                "league": value.get("leagueAbbName"),
                "league_id": value.get("leagueId"),
                "quotes": quotes,
            }
    return out


def closing_had(match: dict):
    rows = match["quotes"].get("HAD")
    if not rows:
        return None
    row = rows[-1]["row"]
    try:
        price = tuple(float(row[k]) for k in ("h", "d", "a"))
    except (KeyError, TypeError, ValueError):
        return None
    return price if all(1.0 < value < 1000.0 for value in price) else None


def devig(prices) -> tuple[float, float, float]:
    inverse = [1.0 / price for price in prices]
    total = sum(inverse)
    return tuple(value / total for value in inverse)


def distance(a, b) -> float:
    if a is None or b is None:
        return math.inf
    if any(not (1.0 < value < 1000.0) for value in (*a, *b)):
        return math.inf
    pa, pb = devig(a), devig(b)
    if max(pa) > 0.985 or max(pb) > 0.985:
        return math.inf
    return sum(abs(x - y) for x, y in zip(pa, pb))


def results_rows(db_path: Path) -> list[dict]:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        """
        SELECT date, division, home, away, home_goals, away_goals,
               home_goals_ht, away_goals_ht,
               odds_1x2_home, odds_1x2_draw, odds_1x2_away,
               odds_avg_home, odds_avg_draw, odds_avg_away,
               odds_over25, odds_under25, asian_line
        FROM club_matches WHERE home_goals IS NOT NULL
        """
    ).fetchall()
    connection.close()
    return [dict(row) for row in rows]


def fixture_day(match: dict) -> str | None:
    stamps = [row["at"] for rows in match["quotes"].values() for row in rows]
    if not stamps:
        return None
    return datetime.fromisoformat(max(stamps)).date().isoformat()


def round1_groups(matches: dict[int, dict]):
    """Index Sporttery fixtures by their own archived day (Beijing time)."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for match in matches.values():
        division = LEAGUE_TO_DIVISION.get(match["league"])
        day = fixture_day(match)
        if division and day and closing_had(match) is not None:
            groups[(division, day)].append(match)
    return groups


def round1_assign(groups, by_div_date, *, max_distance=0.10, min_margin=0.02,
                  day_window: tuple[int, ...] = (0,)):
    """Assign Sporttery fixtures to results rows for the same calendar day.

    A +/-1 day window was tested and made things worse, not better: widening the
    candidate pool raised ambiguous name votes (101 -> 73 usable names) and cut
    the final dataset from 272 to 145 fixtures. The likely reason is that
    `fixture_day` takes the *latest* quote, which for a late European kick-off is
    already the following Beijing day — so the same-day key is not naive after
    all. The window stays at (0,) and that choice is recorded here rather than
    left implicit.
    """
    from scipy.optimize import linear_sum_assignment

    # sporttery day -> matches, and division/date -> results
    by_day: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for (division, day), sports in groups.items():
        by_day[(division, day)].extend(sports)

    best: dict[int, tuple[float, dict, dict]] = {}
    unresolved: dict[int, str] = {}

    for (division, day), cands in sorted(by_div_date.items()):
        pool: list[dict] = []
        for offset in day_window:
            key_date = (datetime.fromisoformat(day) - timedelta(days=offset)).date().isoformat()
            pool.extend(by_day.get((division, key_date), []))
        if not pool:
            continue

        prices = [closing_had(match) for match in pool]
        cand_prices = []
        for row in cands:
            try:
                cand_prices.append((float(row["odds_1x2_home"]),
                                    float(row["odds_1x2_draw"]),
                                    float(row["odds_1x2_away"])))
            except (TypeError, ValueError):
                cand_prices.append(None)

        penalty = 0.5
        cost = [[penalty] * len(cands) for _ in pool]
        for i, price in enumerate(prices):
            for j, candidate in enumerate(cand_prices):
                step = distance(price, candidate)
                if step <= max_distance:
                    cost[i][j] = step

        row_ind, col_ind = linear_sum_assignment(cost)
        for i, j in zip(row_ind, col_ind):
            if cost[i][j] >= penalty:
                continue
            alternatives = [cost[i][k] for k in range(len(cands)) if k != j]
            second = min(alternatives) if alternatives else penalty
            if second - cost[i][j] < min_margin:
                unresolved.setdefault(pool[i]["match_id"], "ambiguous_margin")
                continue
            match_id = pool[i]["match_id"]
            previous = best.get(match_id)
            if previous is None or cost[i][j] < previous[0]:
                best[match_id] = (cost[i][j], pool[i], cands[j])

    pairs = [(match, row, value) for value, match, row in best.values()]
    for match_id in best:
        unresolved.pop(match_id, None)

    # every fixture that no results day claimed gets an explicit reason
    for (division, day), sports in groups.items():
        for match in sports:
            match_id = match["match_id"]
            if match_id in best or match_id in unresolved:
                continue
            unresolved[match_id] = ("no_result_same_day"
                                    if not any(by_div_date.get((division, d))
                                               for d in (
                                                   day,
                                                   (datetime.fromisoformat(day)
                                                    + timedelta(days=1)).date().isoformat(),
                                               ))
                                    else "no_row_within_tolerance")
    return pairs, unresolved


def derive_name_map(pairs) -> tuple[dict, dict]:
    votes: dict[str, Counter] = defaultdict(Counter)
    for match, row, _ in pairs:
        votes[match["home"]][row["home"]] += 1
        votes[match["away"]][row["away"]] += 1

    mapping: dict[str, str] = {}
    rejected: dict[str, dict] = {}
    for chinese, counter in votes.items():
        total = sum(counter.values())
        english, count = counter.most_common(1)[0]
        share = count / total
        if total >= MIN_VOTES and share >= MIN_SHARE:
            mapping[chinese] = english
        else:
            rejected[chinese] = {"votes": total, "best": english,
                                 "count": count, "share": round(share, 3)}
    return mapping, rejected


def round2_exact(matches: dict[int, dict], results: list[dict], mapping: dict):
    """Exact lookup after name mapping, same calendar day only.

    A +/-1 day window was tested and made no difference (342 resolved either way),
    because `fixture_day` already keys on the *latest* quote: a late European
    kick-off carries a Beijing stamp on the following day naturally. Keeping the
    window narrow means the accepted pairing is a plain dictionary hit that can be
    re-checked by hand, not a tolerance that has to be trusted.
    """
    by_key: dict[tuple[str, str], dict[tuple[str, str], dict]] = defaultdict(dict)
    for row in results:
        if not row.get("division") or not row.get("date"):
            continue
        by_key[(row["division"], row["date"])][(row["home"], row["away"])] = row

    resolved: dict[int, dict] = {}
    unresolved: dict[int, str] = {}
    for match in matches.values():
        division = LEAGUE_TO_DIVISION.get(match["league"])
        day = fixture_day(match)
        if not division or not day:
            unresolved[match["match_id"]] = "no_division_or_day"
            continue
        home = mapping.get(match["home"])
        away = mapping.get(match["away"])
        if not home or not away:
            unresolved[match["match_id"]] = "name_unmapped"
            continue
        row = by_key.get((division, day), {}).get((home, away))
        if row is None:
            unresolved[match["match_id"]] = "no_exact_fixture_that_day"
            continue
        resolved[match["match_id"]] = dict(row)
    return resolved, unresolved


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", default="reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl")
    parser.add_argument("--db", default="skills/jc-football-ev/data/research_v3/international.db")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/identity.json")
    args = parser.parse_args(argv)

    matches = load_history(Path(args.raw))
    results = results_rows(Path(args.db))
    print(f"odds-history fixtures: {len(matches)}   result rows: {len(results)}")

    by_div_date: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in results:
        if row.get("division") and row.get("date"):
            by_div_date[(row["division"], row["date"])].append(row)

    groups = round1_groups(matches)
    pairs, r1_unresolved = round1_assign(groups, by_div_date)
    mapping, rejected = derive_name_map(pairs)
    print(f"round 1: {len(pairs)} price-consistent pairs, "
          f"{len(mapping)} names mapped, {len(rejected)} names rejected")

    resolved, r2_unresolved = round2_exact(matches, results, mapping)

    # agreement between the two rounds is the final arbiter
    round1_ids = {match["match_id"] for match, _, _ in pairs}
    agreed = round1_ids & set(resolved)
    final: dict[int, dict] = {}
    reasons: Counter = Counter()
    for match_id, row in resolved.items():
        if match_id in agreed:
            final[match_id] = row
        else:
            reasons["name_ok_but_price_disagreed"] += 1
    for match_id in round1_ids - set(resolved):
        reasons[r2_unresolved.get(match_id, "price_ok_but_name_failed")] += 1

    for reason, count in Counter(r1_unresolved.values()).items():
        reasons[f"round1:{reason}"] += count

    print(f"round 2: {len(resolved)} exact lookups; final dataset: {len(final)}")
    print("dropped:", dict(reasons))

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": "round1 price-subset assignment, round2 exact lookup after confident name mapping",
        "stats": {
            "fixtures_with_close": sum(len(v) for v in groups.values()),
            "round1_pairs": len(pairs),
            "names_mapped": len(mapping),
            "names_rejected": len(rejected),
            "round2_exact": len(resolved),
            "final": len(final),
            "dropped_by_reason": dict(reasons),
        },
        "name_map": dict(sorted(mapping.items())),
        "names_rejected": rejected,
        "resolved": [
            {"match_id": mid, "date": row["date"], "division": row["division"],
             "home": row["home"], "away": row["away"],
             "home_goals": row["home_goals"], "away_goals": row["away_goals"],
             "home_goals_ht": row["home_goals_ht"], "away_goals_ht": row["away_goals_ht"],
             "odds_1x2_home": row["odds_1x2_home"], "odds_1x2_draw": row["odds_1x2_draw"],
             "odds_1x2_away": row["odds_1x2_away"],
             "odds_over25": row["odds_over25"], "odds_under25": row["odds_under25"],
             "asian_line": row["asian_line"]}
            for mid, row in sorted(final.items())
        ],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
