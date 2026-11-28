#!/usr/bin/env python3
"""Rebuild fixture identity from team names only, and measure what the odds gate cost.

The V3.1 pipeline let price decide membership: round 1 assigned fixtures by price
proximity, and 498 fixtures that a name lookup *could* resolve were dropped because
their price pairing had been rejected. That is the circularity under review — the
study then measured price, on a sample selected by price.

This script removes price from the membership decision:

  1. Build the Chinese->English team map from a **high-confidence** subset of
     round-1 pairs only (fixtures whose runner-up margin is in the top decile).
     Names therefore come from price, but only from the pairs where price is
     least ambiguous.
  2. Freeze that map.
  3. Assign identity for **every** fixture by exact (division, date, home, away)
     dictionary lookup. Price plays no part in this step at all.
  4. Report how many fixtures that recovers, and how many of the V3.1 drop
     reasons disappear.

The trade-off is explicit: a name map learned from price pairs can inherit that
selection. The mitigation is to learn it from the most separable pairs, to freeze
it, and to report the map's own consistency (one Chinese name -> at most one
English name) as the falsifiable check.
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


def high_confidence_pairs(pairs, quantile: float = 0.90):
    """Keep only round-1 pairs whose margin is in the top (1 - quantile)."""
    scored = []
    for match, row, cost in pairs:
        # recompute the local margin the same way round1 did
        scored.append((match, row, cost))
    if not scored:
        return []
    margins = sorted((p[0].get("_margin", 0.0) for p in scored), reverse=True)
    if not margins:
        return []
    cutoff = margins[int(len(margins) * (1 - quantile))]
    return [p for p in scored if p[0].get("_margin", 0.0) >= cutoff]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl",
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--db", default="skills/jc-football-ev/data/research_v3/international.db")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/identity_name_first.json")
    parser.add_argument("--margin-quantile", type=float, default=0.90)
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for source in args.raw:
        path = Path(source)
        if not path.exists():
            print(f"skip {path}")
            continue
        matches.update(identity.load_history(path))
    results = identity.results_rows(Path(args.db))
    print(f"fixtures: {len(matches)}   results rows: {len(results)}")

    by_div_date: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in results:
        if row.get("division") and row.get("date"):
            by_div_date[(row["division"], row["date"])].append(row)

    groups = identity.round1_groups(matches)

    # round 1, but keep the per-pair margin so a confidence subset can be taken
    from scipy.optimize import linear_sum_assignment
    pairs = []
    for (division, day), sports in sorted(groups.items()):
        cands = by_div_date.get((division, day), [])
        if not cands:
            continue
        prices = [identity.closing_had(m) for m in sports]
        cand_prices = []
        for row in cands:
            try:
                cand_prices.append((float(row["odds_1x2_home"]), float(row["odds_1x2_draw"]),
                                    float(row["odds_1x2_away"])))
            except (TypeError, ValueError):
                cand_prices.append(None)
        penalty = 0.5
        cost = [[penalty] * len(cands) for _ in sports]
        for i, price in enumerate(prices):
            for j, candidate in enumerate(cand_prices):
                step = identity.distance(price, candidate)
                if step <= 0.10:
                    cost[i][j] = step
        row_ind, col_ind = linear_sum_assignment(cost)
        for i, j in zip(row_ind, col_ind):
            if cost[i][j] >= penalty:
                continue
            alternatives = [cost[i][k] for k in range(len(cands)) if k != j]
            second = min(alternatives) if alternatives else penalty
            margin = second - cost[i][j]
            if margin < 0.02:
                continue
            match = dict(sports[i])
            match["_margin"] = margin
            pairs.append((match, cands[j], cost[i][j]))

    print(f"round 1 accepted pairs: {len(pairs)}")
    subset = high_confidence_pairs(pairs, args.margin_quantile)
    print(f"high-confidence subset (top {1 - args.margin_quantile:.0%} margin): {len(subset)}")

    mapping, rejected = identity.derive_name_map(subset)
    print(f"name map from high-confidence subset: {len(mapping)} names, {len(rejected)} rejected")

    # consistency check: does this map disagree with one learned from all pairs?
    full_map, _ = identity.derive_name_map(pairs)
    disagree = {cn: (mapping[cn], full_map[cn]) for cn in set(mapping) & set(full_map)
                if mapping[cn] != full_map[cn]}
    print(f"disagreements between the two maps: {len(disagree)}")

    # step 3: identity from names alone
    resolved, unresolved = identity.round2_exact(matches, results, mapping)
    print(f"name-only exact lookup resolved: {len(resolved)}")

    # how many of these were dropped by the price-gated pipeline?
    round1_ids = {m["match_id"] for m, _, _ in pairs}
    recovered = sorted(set(resolved) - round1_ids)
    print(f"recovered fixtures that price-gating had excluded: {len(recovered)}")

    # internal consistency of the recovered set: one Chinese name -> one English
    cn_to_en: dict[str, set[str]] = defaultdict(set)
    for match_id in resolved:
        match = matches[match_id]
        row = resolved[match_id]
        cn_to_en[match["home"]].add(row["home"])
        cn_to_en[match["away"]].add(row["away"])
    inconsistent = {cn: sorted(v) for cn, v in cn_to_en.items() if len(v) > 1}

    # duplicate result rows must be zero
    used = Counter((r["date"], r["division"], r["home"], r["away"]) for r in resolved.values())
    dupes = {k: v for k, v in used.items() if v > 1}

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "method": ("name map frozen from the top-margin decile of price pairs; identity "
                   "then assigned by exact dictionary lookup with no price involvement"),
        "margin_quantile": args.margin_quantile,
        "fixtures_in": len(matches),
        "round1_pairs": len(pairs),
        "name_map_source_pairs": len(subset),
        "names_mapped": len(mapping),
        "names_rejected": len(rejected),
        "map_disagreements_vs_full_price_map": len(disagree),
        "map_disagreement_examples": dict(list(disagree.items())[:10]),
        "resolved_by_name_only": len(resolved),
        "recovered_beyond_price_gate": len(recovered),
        "recovered_sample": recovered[:30],
        "name_consistency_violations": len(inconsistent),
        "name_inconsistencies": dict(list(inconsistent.items())[:10]),
        "duplicate_result_rows": len(dupes),
        "name_map": dict(sorted(mapping.items())),
        # a proposal map from ALL pairs is exported for the price-free builder to
        # cross-check; it is never used directly, because it is exactly the
        # price-selected map the review objected to.
        "full_price_map": dict(sorted(full_map.items())),
        "resolved": [{"match_id": mid, **{k: row[k] for k in
                                          ("date", "division", "home", "away",
                                           "home_goals", "away_goals",
                                           "home_goals_ht", "away_goals_ht",
                                           "odds_1x2_home", "odds_1x2_draw", "odds_1x2_away",
                                           "odds_over25", "odds_under25")}}
                     for mid, row in sorted(resolved.items())],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: payload[k] for k in
                      ("names_mapped", "resolved_by_name_only", "recovered_beyond_price_gate",
                       "name_consistency_violations", "duplicate_result_rows")},
                     ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
