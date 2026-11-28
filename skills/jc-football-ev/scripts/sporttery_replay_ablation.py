#!/usr/bin/env python3
"""Walk-forward ablation: does anything beat the Sporttery de-vigged market itself?

Models, all fitted only on data before the test window:

  M0  market          : Sporttery de-vigged probability at decision time (no fit)
  M1  market+drift    : logistic recalibration of M0 plus the price drift feature
  M2  market+goals    : logistic on M0 with a total-goals prior from earlier matches
  M3  market+handicap : logistic on M0 with the handicap line and whether it moved

Comparison is log loss on held-out days, expanding window, with a day-clustered
bootstrap of the *difference* (paired), because that is the only version that
answers "is the extra information worth anything".

With a sample this small the honest outcome is usually NO_INCREMENTAL_VALUE. That
is reported as a finding, not hidden: the point of this file is to make the
market benchmark hard to beat on paper before any daily model is promoted.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

OUTCOMES = ("H", "D", "A")
EPS = 1e-6


def load_rows(path: Path) -> list[dict]:
    rows = [json.loads(line) for line in path.open(encoding="utf-8")]
    return [row for row in rows if row.get("status") == "ok"]


def representative(rows: list[dict], offset: float) -> list[dict]:
    """One row per fixture at the given decision offset."""
    chosen = {}
    for row in rows:
        if abs(row["offset_hours"] - offset) < 1e-9:
            chosen[row["match_id"]] = row
    return sorted(chosen.values(), key=lambda r: (r["date"], r["match_id"]))


def market_probs(row: dict) -> dict:
    p = row["decision_prob"]
    total = sum(p)
    return {key: value / total for key, value in zip(OUTCOMES, p)}


def log_loss_of(probs: list[dict], actual: list[str]) -> float:
    return -sum(math.log(max(row[outcome], EPS)) for row, outcome in zip(probs, actual)) / len(probs)


def cluster_delta(rows: list[dict], a: list[dict], b: list[dict], rounds: int = 800,
                  seed: int = 20261128):
    """Bootstrap the paired log-loss difference (a - b), clustered by day."""
    by_day: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        by_day[row["date"]].append(index)
    days = list(by_day)
    rng = random.Random(seed)
    deltas = []
    for _ in range(rounds):
        sample: list[int] = []
        for _ in range(len(days)):
            sample.extend(by_day[rng.choice(days)])
        if not sample:
            continue
        actual = [rows[i]["result"] for i in sample]
        la = log_loss_of([a[i] for i in sample], actual)
        lb = log_loss_of([b[i] for i in sample], actual)
        deltas.append(la - lb)
    deltas.sort()
    if not deltas:
        return None, None, None
    lo = deltas[int(0.025 * (len(deltas) - 1))]
    hi = deltas[int(0.975 * (len(deltas) - 1))]
    point = log_loss_of(a, [r["result"] for r in rows]) - log_loss_of(b, [r["result"] for r in rows])
    return round(point, 4), round(lo, 4), round(hi, 4)


def design_matrix(rows: list[dict], features: str) -> np.ndarray:
    columns = []
    for row in rows:
        probs = market_probs(row)
        base = [math.log(max(probs[key], EPS)) for key in OUTCOMES]
        extra: list[float] = []
        if "drift" in features:
            extra.extend([row["drift_home"], row["drift_draw"], row["drift_away"]])
        if "goals" in features:
            extra.append(row["updates_used"])
        if "handicap" in features:
            line = row.get("handicap_line")
            extra.append(float(line) if line is not None else 0.0)
            moved = row.get("handicap_moved")
            extra.append(1.0 if moved else 0.0)
        if "margin" in features:
            extra.append(row.get("overround_decision") or 0.0)
        columns.append(base + extra)
    return np.asarray(columns, dtype=float)


def fit_predict(train: list[dict], test: list[dict], features: str) -> tuple[list[dict], bool]:
    """Fit on train, predict on test. Returns (probs, fitted)."""
    if len(train) < 60:
        return [market_probs(row) for row in test], False
    X_train = design_matrix(train, features)
    y_train = np.array([OUTCOMES.index(row["result"]) for row in train])
    model = LogisticRegression(max_iter=2000, C=1.0)
    try:
        model.fit(X_train, y_train)
    except Exception:
        return [market_probs(row) for row in test], False
    X_test = design_matrix(test, features)
    predicted = model.predict_proba(X_test)
    out = []
    for row in predicted:
        vector = np.clip(row, EPS, None)
        vector = vector / vector.sum()
        out.append(dict(zip(OUTCOMES, (float(v) for v in vector))))
    return out, True


def expanding_window(rows: list[dict], features: str, *, min_train_days: int = 15):
    """Test each day using only earlier days."""
    days = sorted({row["date"] for row in rows})
    by_day: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_day[row["date"]].append(row)

    market, model_out, indices = [], [], []
    fitted_days = 0
    for position, day in enumerate(days):
        if position < min_train_days:
            continue
        train = [row for earlier in days[:position] for row in by_day[earlier]]
        test = by_day[day]
        predictions, fitted = fit_predict(train, test, features)
        if not fitted:
            continue
        fitted_days += 1
        for row, prediction in zip(test, predictions):
            market.append(market_probs(row))
            model_out.append(prediction)
            indices.append(row)
    return indices, market, model_out, fitted_days


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit", default="reports/research/v3.1_sporttery_replay/pit_dataset.jsonl")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/ablation_report.json")
    parser.add_argument("--offset", type=float, default=0.0)
    parser.add_argument("--bootstrap", type=int, default=600)
    args = parser.parse_args(argv)

    rows = representative(load_rows(Path(args.pit)), args.offset)
    print(f"fixtures at offset {args.offset}h: {len(rows)}  days: {len({r['date'] for r in rows})}")
    if len(rows) < 60:
        print("sample too small for an expanding-window ablation; writing BLOCKED report")
        Path(args.out).write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "status": "BLOCKED",
            "reason": "fewer than 60 fixtures at the chosen decision point",
            "n": len(rows),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "offset_hours": args.offset,
        "n_fixtures": len(rows),
        "n_days": len({r["date"] for r in rows}),
        "models": {},
    }

    market_only = [market_probs(row) for row in rows]
    actual = [row["result"] for row in rows]
    report["models"]["M0_market"] = {
        "log_loss_in_sample_reference": round(log_loss_of(market_only, actual), 4),
        "note": "no fitting; this is the benchmark every other row must beat",
    }

    for name, features in (("M1_market_drift", "drift"),
                            ("M2_market_activity", "goals"),
                            ("M3_market_handicap", "handicap"),
                            ("M4_market_drift_margin", "drift+margin"),
                            ("M5_all", "drift+goals+handicap+margin")):
        indices, market, model_out, fitted_days = expanding_window(rows, features)
        if len(indices) < 40:
            report["models"][name] = {"status": "INSUFFICIENT", "n": len(indices)}
            continue
        test_actual = [row["result"] for row in indices]
        ll_market = log_loss_of(market, test_actual)
        ll_model = log_loss_of(model_out, test_actual)
        delta, lo, hi = cluster_delta(indices, model_out, market, rounds=args.bootstrap)
        report["models"][name] = {
            "n_test_fixtures": len(indices),
            "fitted_days": fitted_days,
            "log_loss_market": round(ll_market, 4),
            "log_loss_model": round(ll_model, 4),
            "delta_log_loss_model_minus_market": delta,
            "delta_ci95": [lo, hi],
            "improves_if_negative_and_ci_excludes_zero": bool(hi is not None and hi < 0),
            "verdict": ("VALIDATED" if hi is not None and hi < 0 else "NO_INCREMENTAL_VALUE"),
        }
        print(f"  {name:<26} n={len(indices):<4} market={ll_market:.4f} model={ll_model:.4f} "
              f"delta={delta} ci=[{lo},{hi}]")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
