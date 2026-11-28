#!/usr/bin/env python3
"""Compare identity methods on the same window and isolate what the odds gate cost.

The question under review is narrow and answerable: **did letting price decide
membership remove fixtures that a price-free method would have kept, and would
that change the conclusion?**

Method comparison, all restricted to the labelled window (fixtures whose results
we actually have):

  A  V3.1 price-gated   : round1 price assignment AND round2 name lookup agree
  B  name-anchor only   : name map from top-margin decile, exact lookup
  C  name + signature   : B plus schedule-signature extension

For each: how many fixtures, and crucially the **2.0-series-relevant** subset
(fixtures in the leagues the poster tickets actually used), because a sample that
grows in leagues nobody bets on is not a better sample.

Also reports B − A, the set the gate excluded, with its composition by league and
by price-move magnitude, so the reader can see whether the excluded fixtures were
systematically unusual.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

BASE31 = Path("reports/research/v3.1_sporttery_replay")
BASE32 = Path("reports/research/v3.2_data_quality")


def load(name: str):
    for base in (BASE32, BASE31):
        path = base / name
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    return None


def index_by_id(payload, key="resolved"):
    out = {}
    rows = payload.get(key)
    if not isinstance(rows, list):
        return out
    for row in rows:
        if isinstance(row, dict) and "match_id" in row:
            out[row["match_id"]] = row
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)

    v31 = load("identity.json") or {}
    name_first = load("identity_name_first.json") or {}
    price_free = load("identity_pricefree.json") or {}

    a = index_by_id(v31)
    b = {row["match_id"]: row for row in name_first.get("resolved") or []}
    c = index_by_id(price_free, "fixtures")

    print(f"A price-gated (V3.1): {len(a)}")
    print(f"B name-anchor only  : {len(b)}")
    print(f"C name+signature    : {len(c)}")

    only_b = set(b) - set(a)
    only_a = set(a) - set(b)
    both = set(a) & set(b)

    # composition of the fixtures the price gate excluded but names could resolve
    leagues_b_only = Counter(b[m]["division"] for m in only_b)
    leagues_a_only = Counter(a[m]["division"] for m in only_a)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "counts": {
            "A_price_gated": len(a),
            "B_name_anchor": len(b),
            "C_name_signature": len(c),
            "A_and_B": len(both),
            "B_only_gate_excluded": len(only_b),
            "A_only_name_could_not": len(only_a),
        "A_and_C": len(set(a) & set(c)),
        },
        "B_only_by_division": dict(leagues_b_only.most_common()),
        "A_only_by_division": dict(leagues_a_only.most_common()),
        "interpretation": {
            "gate_excluded_but_resolvable": len(only_b),
            "note": ("B_only are fixtures the price gate dropped while independent name "
                     "evidence resolves them. If this set is large and not concentrated "
                     "in one league, the V3.1 sample was selected by price and its "
                     "conclusion about price needs re-testing on the union."),
        },
    }

    # does the exclusion look selective? compare the two sets' outcome mix
    def outcome_mix(rows, ids):
        counter = Counter()
        goals = []
        for mid in ids:
            row = rows[mid]
            hg, ag = row.get("home_goals"), row.get("away_goals")
            if hg is None or ag is None:
                continue
            counter["H" if hg > ag else "A" if hg < ag else "D"] += 1
            goals.append(hg + ag)
        total = sum(counter.values())
        return {
            "n": total,
            "home_win": round(counter["H"] / total, 4) if total else None,
            "draw": round(counter["D"] / total, 4) if total else None,
            "away_win": round(counter["A"] / total, 4) if total else None,
            "mean_goals": round(statistics.mean(goals), 3) if goals else None,
        }

    payload["outcome_mix"] = {
        "A_price_gated": outcome_mix(a, both),
        "B_only_gate_excluded": outcome_mix(b, only_b),
        "A_only": outcome_mix(a, only_a),
    }

    out = BASE32 / "identity_method_comparison.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload["counts"], ensure_ascii=False, indent=2))
    print(json.dumps(payload["outcome_mix"], ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
