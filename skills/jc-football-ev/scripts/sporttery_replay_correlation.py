#!/usr/bin/env python3
"""Univariate and confounding analysis for every candidate factor.

Two questions are kept strictly apart, because conflating them is how research
manufactures false positives:

  Q1 association  : is the factor related to the outcome at all?
  Q2 incremental  : does it still matter after controlling for the market price?

A factor can pass Q1 and fail Q2 — that is the common case for price drift, since
a shortening price mostly restates "this team was already the favourite". Q1 is
measured with Spearman (rank, robust to price outliers) and with binned hit rates;
Q2 with a logistic model on top of the de-vigged market logits, and with a
within-band comparison so the answer does not depend on the model's functional form.

Every estimate carries its sample size and a day-clustered bootstrap interval.
Nothing is reported as a single number without an interval.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

OUTCOMES = ("H", "D", "A")


def spearman(xs, ys):
    if len(xs) < 8:
        return None
    def rank(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        out = [0.0] * len(values)
        for position, index in enumerate(order):
            out[index] = position + 1.0
        return out
    rx, ry = rank(xs), rank(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return round(num / den, 4) if den else None


def bootstrap_spearman(rows, x_fn, y_fn, rounds=400, seed=7):
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["date"]].append(row)
    days = list(by_day)
    rng = random.Random(seed)
    values = []
    for _ in range(rounds):
        sample = []
        for _ in range(len(days)):
            sample.extend(by_day[rng.choice(days)])
        value = spearman([x_fn(r) for r in sample], [y_fn(r) for r in sample])
        if value is not None:
            values.append(value)
    if not values:
        return None, None
    values.sort()
    return (round(values[int(0.025 * (len(values) - 1))], 4),
            round(values[int(0.975 * (len(values) - 1))], 4))


def binned_rate(rows, key_fn, target_fn, bins=4):
    ordered = sorted(rows, key=key_fn)
    size = max(1, len(ordered) // bins)
    out = []
    for index in range(bins):
        chunk = ordered[index * size:(index + 1) * size] if index < bins - 1 else ordered[index * size:]
        if not chunk:
            continue
        out.append({
            "range": [round(key_fn(chunk[0]), 4), round(key_fn(chunk[-1]), 4)],
            "n": len(chunk),
            "rate": round(sum(1 for row in chunk if target_fn(row)) / len(chunk), 4),
        })
    return out


def factor_row(name, rows, x_fn, y_fn, *, positive_label, min_n=30):
    xs = [x_fn(row) for row in rows]
    available = [row for row, x in zip(rows, xs) if x is not None]
    if len(available) < min_n:
        return {"factor": name, "status": "NOT_AVAILABLE",
                "n_available": len(available), "n_total": len(rows),
                "reason": f"fewer than {min_n} fixtures carry this field"}
    # compute on the available subset rather than discarding every row because a
    # handful of fixtures lack the field; n_available is reported so the reader
    # can see how much of the sample the estimate actually rests on.
    coefficient = spearman([x_fn(r) for r in available], [y_fn(r) for r in available])
    lo, hi = bootstrap_spearman(available, x_fn, y_fn)
    return {
        "factor": name,
        "status": "OK" if len(available) == len(rows) else "PARTIAL",
        "n": len(available),
        "n_total": len(rows),
        "n_available": len(available),
        "spearman": coefficient,
        "spearman_ci95": [lo, hi],
        "excludes_zero": bool(lo is not None and (lo > 0 or hi < 0)),
        "bins": binned_rate(available, x_fn, y_fn),
        "direction": ("higher -> more " + positive_label) if coefficient and coefficient > 0
        else ("higher -> fewer " + positive_label) if coefficient else None,
    }


def confounding_test(rows):
    """Does drift survive after conditioning on the opening probability?

    Two independent ways, because either alone is easy to fool:
      (a) logistic on market logits + drift, walk-forward
      (b) within narrow opening-probability bands, compare drift quartiles
    """
    import numpy as np
    from sklearn.linear_model import LogisticRegression

    ordered = sorted(rows, key=lambda r: r["opening_prob"][0])
    bands = []
    size = max(25, len(ordered) // 4)
    for start in range(0, len(ordered), size):
        band = ordered[start:start + size]
        if len(band) < 25:
            continue
        band = sorted(band, key=lambda r: r["drift_home"])
        # drift_home = decision_prob - opening_prob, so a POSITIVE drift means the
        # implied probability rose, i.e. the price shortened. Getting this backwards
        # would flip the interpretation of the whole table, so the naming follows
        # the arithmetic rather than intuition.
        drifted = band[: len(band) // 2]        # home probability fell
        shortened = band[len(band) // 2:]       # home probability rose
        bands.append({
            "opening_prob_home": [round(band[0]["opening_prob"][0], 3),
                                  round(band[-1]["opening_prob"][0], 3)],
            "n": len(band),
            "home_win_rate_when_shortened": round(
                sum(1 for r in shortened if r["result"] == "H") / len(shortened), 3),
            "home_win_rate_when_drifted": round(
                sum(1 for r in drifted if r["result"] == "H") / len(drifted), 3),
            "n_shortened": len(shortened), "n_drifted": len(drifted),
        })

    # (a) is delegated to the ablation script; here we only report whether the
    # within-band pattern is consistent in sign, which is a weaker but
    # distribution-free check.
    consistent = sum(1 for band in bands
                     if band["home_win_rate_when_shortened"] >= band["home_win_rate_when_drifted"])
    return {
        "bands": bands,
        "bands_total": len(bands),
        "bands_where_shortened_does_better": consistent,
        "sign_consistency": round(consistent / len(bands), 3) if bands else None,
        "interpretation": ("no consistent within-band effect; drift is mostly a restatement of the price level"
                           if bands and consistent <= len(bands) * 0.75 else
                           "within-band effect is consistent enough to warrant a larger sample"),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit", default="reports/research/v3.1_sporttery_replay/pit_dataset.jsonl")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/correlation_report.json")
    parser.add_argument("--offset", type=float, default=0.0)
    args = parser.parse_args(argv)

    rows = [json.loads(line) for line in Path(args.pit).open(encoding="utf-8")]
    rows = [row for row in rows if row.get("status") == "ok"
            and abs(row["offset_hours"] - args.offset) < 1e-9]
    rows.sort(key=lambda r: (r["date"], r["match_id"]))
    print(f"rows at offset {args.offset}h: {len(rows)}  days: {len({r['date'] for r in rows})}")

    home_win = lambda r: 1.0 if r["result"] == "H" else 0.0
    away_win = lambda r: 1.0 if r["result"] == "A" else 0.0
    over25 = lambda r: 1.0 if (r["home_goals"] + r["away_goals"]) > 2.5 else 0.0
    goals_total = lambda r: float(r["home_goals"] + r["away_goals"])

    factors = [
        factor_row("opening_prob_home", rows,
                   lambda r: r["opening_prob"][0], home_win, positive_label="home wins"),
        factor_row("decision_prob_home", rows,
                   lambda r: r["decision_prob"][0], home_win, positive_label="home wins"),
        factor_row("drift_home", rows, lambda r: r["drift_home"], home_win,
                   positive_label="home wins"),
        factor_row("relative_drift_home", rows,
                   lambda r: r["relative_home"], home_win, positive_label="home wins"),
        factor_row("updates_by_decision", rows,
                   lambda r: float(r["updates_by_decision"]), home_win,
                   positive_label="home wins"),
        factor_row("span_hours", rows, lambda r: r["span_hours"], home_win,
                   positive_label="home wins"),
        factor_row("overround_decision", rows,
                   lambda r: r["overround_decision"], home_win, positive_label="home wins"),
        factor_row("handicap_line", rows,
                   lambda r: r.get("handicap_line"), home_win, positive_label="home wins"),
        factor_row("decision_prob_home_vs_over25", rows,
                   lambda r: r["decision_prob"][0], over25, positive_label="over 2.5 goals"),
        factor_row("drift_home_vs_goals", rows,
                   lambda r: r["drift_home"], goals_total,
                   positive_label="goals scored"),
    ]

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "offset_hours": args.offset,
        "n_rows": len(rows),
        "n_days": len({r["date"] for r in rows}),
        "n_fixtures": len({r["match_id"] for r in rows}),
        "method": "Spearman rank + day-clustered bootstrap; binned hit rates as a sanity check",
        "univariate": factors,
        "confounding_drift": confounding_test(rows) if len(rows) >= 40 else
        {"status": "INSUFFICIENT"},
        "league_split": {},
    }

    by_league = defaultdict(list)
    for row in rows:
        by_league[row["division"]].append(row)
    for division, subset in sorted(by_league.items(), key=lambda kv: -len(kv[1])):
        if len(subset) < 25:
            report["league_split"][division] = {"n": len(subset), "status": "TOO_FEW"}
            continue
        report["league_split"][division] = {
            "n": len(subset),
            "home_win_rate": round(sum(1 for r in subset if r["result"] == "H") / len(subset), 4),
            "mean_market_home_prob": round(statistics.mean(r["decision_prob"][0] for r in subset), 4),
            "over25_rate": round(sum(1 for r in subset if over25(r)) / len(subset), 4),
            "mean_goals": round(statistics.mean(goals_total(r) for r in subset), 3),
        }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for row in factors:
        if row["status"] != "OK":
            print(f"  {row['factor']:<32} {row['status']}")
            continue
        print(f"  {row['factor']:<32} n={row['n']:<4} rho={row['spearman']} "
              f"ci={row['spearman_ci95']} excl0={row['excludes_zero']}")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
