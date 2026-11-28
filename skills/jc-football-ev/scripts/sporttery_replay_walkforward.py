#!/usr/bin/env python3
"""Walk-forward stability: is any effect present in more than one time window?

A single expanding-window comparison can be dominated by one month. This splits
the sample into consecutive folds of match days and repeats the same test in each,
so an effect that only exists in one fold is visible as such instead of averaging
into a reassuring number.

Reported per fold: n, market log loss, model log loss, delta, and the sign of the
learned drift coefficient. A factor worth promoting must have the same delta sign
in most folds *and* a pooled CI that excludes zero — one of the two is not enough.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

OUTCOMES = ("H", "D", "A")
EPS = 1e-6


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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit", default="reports/research/v3.1_sporttery_replay/pit_dataset.jsonl")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/walk_forward_report.json")
    parser.add_argument("--folds", type=int, default=4)
    parser.add_argument("--offset", type=float, default=0.0)
    args = parser.parse_args(argv)

    rows = [json.loads(line) for line in Path(args.pit).open(encoding="utf-8")]
    rows = [r for r in rows if r.get("status") == "ok"
            and abs(r["offset_hours"] - args.offset) < 1e-9]
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["date"]].append(row)
    days = sorted(by_day)
    print(f"rows: {len(rows)}  days: {len(days)}  folds: {args.folds}")

    if len(days) < args.folds * 3:
        payload = {"status": "BLOCKED", "reason": "too few days for the requested fold count",
                   "days": len(days)}
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                  encoding="utf-8")
        print("BLOCKED: too few days")
        return 0

    size = len(days) // args.folds
    folds = [days[i * size:(i + 1) * size] if i < args.folds - 1 else days[i * size:]
             for i in range(args.folds)]

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "offset_hours": args.offset,
        "n_rows": len(rows),
        "n_days": len(days),
        "folds": [],
    }

    for label in ("drift", "handicap", "activity"):
        fold_rows = []
        for index, window in enumerate(folds):
            train = [row for day in days if day < window[0] for row in by_day[day]]
            test = [row for day in window for row in by_day[day]]
            if len(train) < 80 or len(test) < 20:
                fold_rows.append({"fold": index, "status": "INSUFFICIENT",
                                  "n_train": len(train), "n_test": len(test)})
                continue
            X_train = features(train, label)
            y_train = np.array([OUTCOMES.index(row["result"]) for row in train])
            try:
                model = LogisticRegression(max_iter=2000, C=1.0)
                model.fit(X_train, y_train)
            except Exception:
                fold_rows.append({"fold": index, "status": "FIT_FAILED"})
                continue
            X_test = features(test, label)
            predicted = model.predict_proba(X_test)
            model_probs = [dict(zip(OUTCOMES, (float(v) for v in row)))
                           for row in predicted]
            market = [market_probs(row) for row in test]
            actual = [row["result"] for row in test]
            # sign of the drift coefficient for the home outcome, if present
            coef_sign = None
            if label == "drift" and model.coef_.shape[0] >= 1:
                column = X_train.shape[1] - 3  # first appended drift column
                coef_sign = int(np.sign(model.coef_[0][column]))
            fold_rows.append({
                "fold": index,
                "n_train": len(train),
                "n_test": len(test),
                "date_range": [window[0], window[-1]],
                "market_log_loss": round(log_loss(market, actual), 4),
                "model_log_loss": round(log_loss(model_probs, actual), 4),
                "delta": round(log_loss(model_probs, actual) - log_loss(market, actual), 4),
                "drift_coef_sign_home": coef_sign,
            })
        usable = [row for row in fold_rows if "delta" in row]
        signs = [row["delta"] for row in usable]
        report["folds"].append({
            "feature_set": label,
            "per_fold": fold_rows,
            "folds_usable": len(usable),
            "folds_where_model_better": sum(1 for d in signs if d < 0),
            "consistent": bool(signs and (all(d < 0 for d in signs) or all(d > 0 for d in signs))),
        })

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for block in report["folds"]:
        print(f"  {block['feature_set']:<10} usable={block['folds_usable']} "
              f"better_in={block['folds_where_model_better']} consistent={block['consistent']}")
        for row in block["per_fold"]:
            if "delta" in row:
                print(f"      fold{row['fold']} {row['date_range']} n={row['n_test']:<3} "
                      f"delta={row['delta']:+.4f}")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
