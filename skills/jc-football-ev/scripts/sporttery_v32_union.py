#!/usr/bin/env python3
"""Build the union sample (price-gated ∪ price-free) and re-run the core test on it.

The V3.1 review's central worry is testable: if letting price decide membership
biased the sample, then the price-gated set and a price-free set should **disagree
in composition**, and the conclusion should be checked on their union.

This module:

  1. Loads both resolved sets and takes the union (deduplicated by fixtures).
  2. Re-derives the decision-time feature row for every union fixture from the raw
     odds history, using the same as-of join as V3.1 (no new logic).
  3. Re-runs the market baseline and the drift/handicap/activity ablation on the
     union, plus on each subset separately, so any change is attributable.

If the union produces the same verdict as the price-gated subset, the gate did not
drive the conclusion. If it flips, the original conclusion was an artefact.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sporttery_replay_identity as identity  # noqa: E402
import sporttery_replay_pit as pit  # noqa: E402

OUTCOMES = ("H", "D", "A")
EPS = 1e-6
BASE31 = Path("reports/research/v3.1_sporttery_replay")
BASE32 = Path("reports/research/v3.2_data_quality")


def market_probs(row):
    p = row["decision_prob"]
    total = sum(p)
    return {k: v / total for k, v in zip(OUTCOMES, p)}


def log_loss(probs, actual):
    return -sum(math.log(max(p[o], EPS)) for p, o in zip(probs, actual)) / len(probs)


def features(rows, kind):
    out = []
    for row in rows:
        probs = market_probs(row)
        base = [math.log(max(probs[k], EPS)) for k in OUTCOMES]
        if kind == "drift":
            base += [row["drift_home"], row["drift_draw"], row["drift_away"]]
        elif kind == "handicap":
            line = row.get("handicap_line")
            base += [float(line) if line is not None else 0.0,
                     1.0 if row.get("handicap_moved") else 0.0]
        elif kind == "activity":
            base += [float(row["updates_by_decision"])]
        out.append(base)
    return np.asarray(out, dtype=float)


def expanding_window(rows, kind, min_train_days=15):
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["date"]].append(row)
    days = sorted(by_day)
    market, model, idx = [], [], []
    for position, day in enumerate(days):
        if position < min_train_days:
            continue
        train = [r for d in days[:position] for r in by_day[d]]
        test = by_day[day]
        if len(train) < 60:
            continue
        try:
            fit = LogisticRegression(max_iter=2000, C=1.0)
            fit.fit(features(train, kind),
                    np.array([OUTCOMES.index(r["result"]) for r in train]))
            predicted = fit.predict_proba(features(test, kind))
        except Exception:
            continue
        for row, vector in zip(test, predicted):
            vector = np.clip(vector, EPS, None)
            vector = vector / vector.sum()
            market.append(market_probs(row))
            model.append(dict(zip(OUTCOMES, (float(v) for v in vector))))
            idx.append(row)
    return idx, market, model


def cluster_delta(rows, a, b, rounds=600, seed=20261129):
    import random
    by_day = defaultdict(list)
    for i, row in enumerate(rows):
        by_day[row["date"]].append(i)
    days = list(by_day)
    rng = random.Random(seed)
    deltas = []
    for _ in range(rounds):
        sample = []
        for _ in range(len(days)):
            sample.extend(by_day[rng.choice(days)])
        if not sample:
            continue
        actual = [rows[i]["result"] for i in sample]
        deltas.append(log_loss([a[i] for i in sample], actual)
                      - log_loss([b[i] for i in sample], actual))
    deltas.sort()
    if not deltas:
        return None, None, None
    point = log_loss(a, [r["result"] for r in rows]) - log_loss(b, [r["result"] for r in rows])
    return (round(point, 4),
            round(deltas[int(0.025 * (len(deltas) - 1))], 4),
            round(deltas[int(0.975 * (len(deltas) - 1))], 4))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", nargs="+", default=[
        "reports/research/v3.1_sporttery_replay/odds_history/raw_history.jsonl",
        "reports/research/v3.2_data_quality/odds_history/raw_history.jsonl",
    ])
    parser.add_argument("--out", default=str(BASE32 / "union_ablation.json"))
    args = parser.parse_args(argv)

    matches: dict[int, dict] = {}
    for source in args.raw:
        path = Path(source)
        if path.exists():
            matches.update(identity.load_history(path))

    # ---- gather resolved sets -------------------------------------------
    gated = json.loads((BASE31 / "identity.json").read_text(encoding="utf-8"))
    gated_rows = {r["match_id"]: r for r in gated["resolved"]}
    pricefree = json.loads((BASE32 / "identity_pricefree.json").read_text(encoding="utf-8"))
    free_rows = {r["match_id"]: r for r in pricefree["fixtures"]}

    union_ids = set(gated_rows) | set(free_rows)
    print(f"price-gated: {len(gated_rows)}  price-free: {len(free_rows)}  union: {len(union_ids)}")
    print(f"overlap: {len(set(gated_rows) & set(free_rows))}")

    def make_rows(ids):
        out = []
        for mid in sorted(ids):
            resolved = free_rows.get(mid) or gated_rows.get(mid)
            match = matches.get(mid)
            if not resolved or not match:
                continue
            # rebuild the offset-0 feature row from raw odds (same as-of logic)
            built = pit.build_rows(match, resolved)
            chosen = next((r for r in built if r.get("status") == "ok"
                           and abs(r["offset_hours"]) < 1e-9), None)
            if chosen is None:
                continue
            out.append(chosen)
        return out

    samples = {
        "gated": make_rows(set(gated_rows)),
        "pricefree": make_rows(set(free_rows)),
        "union": make_rows(union_ids),
        "gate_excluded_only": make_rows(set(free_rows) - set(gated_rows)),
    }
    for name, rows in samples.items():
        days = len({r["date"] for r in rows})
        print(f"  {name}: {len(rows)} fixtures, {days} days")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "counts": {name: len(rows) for name, rows in samples.items()},
        "overlap": {
            "gated_and_pricefree": len(set(gated_rows) & set(free_rows)),
            "gate_excluded_but_resolvable": len(set(free_rows) - set(gated_rows)),
            "gated_only": len(set(gated_rows) - set(free_rows)),
        },
        "results": {},
    }

    for name, rows in samples.items():
        if len(rows) < 80:
            report["results"][name] = {"status": "INSUFFICIENT", "n": len(rows)}
            continue
        market = [market_probs(r) for r in rows]
        actual = [r["result"] for r in rows]
        block = {
            "n": len(rows),
            "days": len({r["date"] for r in rows}),
            "market_log_loss": round(log_loss(market, actual), 4),
            "uniform_log_loss": round(math.log(3), 4),
            "home_win_rate": round(sum(1 for r in rows if r["result"] == "H") / len(rows), 4),
            "mean_market_home_prob": round(
                sum(r["decision_prob"][0] for r in rows) / len(rows), 4),
            "mean_goals": round(sum(r["home_goals"] + r["away_goals"] for r in rows) / len(rows), 3),
            "models": {},
        }
        for kind in ("drift", "handicap", "activity"):
            idx, mk, md = expanding_window(rows, kind)
            if len(idx) < 60:
                block["models"][kind] = {"status": "INSUFFICIENT", "n": len(idx)}
                continue
            test_actual = [r["result"] for r in idx]
            ll_market = log_loss(mk, test_actual)
            ll_model = log_loss(md, test_actual)
            delta, lo, hi = cluster_delta(idx, md, mk)
            block["models"][kind] = {
                "n_test": len(idx),
                "log_loss_market": round(ll_market, 4),
                "log_loss_model": round(ll_model, 4),
                "delta": delta,
                "delta_ci95": [lo, hi],
                "verdict": ("VALIDATED" if hi is not None and hi < 0
                            else "NO_INCREMENTAL_VALUE"),
            }
        report["results"][name] = block
        print(f"  [{name}] market={block['market_log_loss']} "
              + " ".join(f"{k}:{v.get('delta')}" for k, v in block["models"].items()
                         if "delta" in v))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
