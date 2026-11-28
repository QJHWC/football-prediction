#!/usr/bin/env python3
"""Baselines and factor tests on the point-in-time Sporttery dataset.

Three distinct questions are answered separately, never merged:

  A. How good is the Sporttery de-vigged closing market itself?  (Log loss, Brier,
     RPS, accuracy, calibration by probability bin.)
  B. Does the market move carry information *beyond* the price level?  This is the
     "drift has incremental value" question, tested after controlling for the
     initial probability, so a shortening price on an already-short favourite is
     not mistaken for signal.
  C. Do the six strategy families behave differently?  A fixture only answers
     "would a leg have won", not "would the ticket have won", so family results are
     labelled leg-level and never presented as ticket returns.

All uncertainty is a cluster bootstrap over match days: legs inside one ticket or
one weekend share shocks, so treating them as independent would understate error.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

OUTCOMES = ("H", "D", "A")


def log_loss(probs: list[dict], actual: list[str]) -> float:
    total = 0.0
    for row, outcome in zip(probs, actual):
        total -= math.log(max(row[outcome], 1e-12))
    return total / len(probs)


def brier(probs: list[dict], actual: list[str]) -> float:
    total = 0.0
    for row, outcome in zip(probs, actual):
        vector = [row[k] for k in OUTCOMES]
        target = [1.0 if k == outcome else 0.0 for k in OUTCOMES]
        total += sum((p - t) ** 2 for p, t in zip(vector, target))
    return total / len(probs)


def rps(probs: list[dict], actual: list[str]) -> float:
    total = 0.0
    for row, outcome in zip(probs, actual):
        cumulative_p = 0.0
        cumulative_t = 0.0
        score = 0.0
        for key in OUTCOMES[:-1]:
            cumulative_p += row[key]
            cumulative_t += 1.0 if key == outcome else 0.0
            score += (cumulative_p - cumulative_t) ** 2
        total += score / (len(OUTCOMES) - 1)
    return total / len(probs)


def accuracy(probs: list[dict], actual: list[str]) -> float:
    hits = sum(1 for row, outcome in zip(probs, actual)
               if max(OUTCOMES, key=lambda k: row[k]) == outcome)
    return hits / len(probs)


def calibration_bins(probs: list[dict], actual: list[str], bins: int = 5) -> list[dict]:
    pairs = []
    for row, outcome in zip(probs, actual):
        for key in OUTCOMES:
            pairs.append((row[key], 1.0 if key == outcome else 0.0))
    pairs.sort()
    out = []
    size = max(1, len(pairs) // bins)
    for index in range(bins):
        chunk = pairs[index * size:(index + 1) * size] if index < bins - 1 else pairs[index * size:]
        if not chunk:
            continue
        predicted = sum(p for p, _ in chunk) / len(chunk)
        observed = sum(t for _, t in chunk) / len(chunk)
        out.append({"bin": index, "n": len(chunk),
                    "predicted": round(predicted, 4),
                    "observed": round(observed, 4),
                    "gap": round(observed - predicted, 4)})
    return out


def ece(probs: list[dict], actual: list[str], bins: int = 10) -> float:
    pairs = []
    for row, outcome in zip(probs, actual):
        for key in OUTCOMES:
            pairs.append((row[key], 1.0 if key == outcome else 0.0))
    pairs.sort()
    total = 0.0
    for index in range(bins):
        lo = index / bins
        hi = (index + 1) / bins
        chunk = [pair for pair in pairs if lo <= pair[0] < hi] if index < bins - 1 \
            else [pair for pair in pairs if pair[0] >= lo]
        if not chunk:
            continue
        predicted = sum(p for p, _ in chunk) / len(chunk)
        observed = sum(t for _, t in chunk) / len(chunk)
        total += len(chunk) / len(pairs) * abs(observed - predicted)
    return total


def cluster_bootstrap(rows: list[dict], statistic, rounds: int = 400, seed: int = 20261128):
    """Resample whole match days, not individual legs."""
    by_day: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_day[row["date"]].append(row)
    days = list(by_day)
    rng = random.Random(seed)
    values = []
    for _ in range(rounds):
        sample = []
        for _ in range(len(days)):
            sample.extend(by_day[rng.choice(days)])
        if not sample:
            continue
        values.append(statistic(sample))
    values.sort()
    if not values:
        return None, None
    lo = values[int(0.025 * (len(values) - 1))]
    hi = values[int(0.975 * (len(values) - 1))]
    return round(lo, 4), round(hi, 4)


def spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 5:
        return None
    def rank(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        ranks = [0.0] * len(values)
        for position, index in enumerate(order):
            ranks[index] = position + 1.0
        return ranks
    rx, ry = rank(xs), rank(ys)
    mx = sum(rx) / len(rx)
    my = sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return round(num / den, 4) if den else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit", default="reports/research/v3.1_sporttery_replay/pit_dataset.jsonl")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/baseline_report.json")
    parser.add_argument("--bootstrap", type=int, default=400)
    args = parser.parse_args(argv)

    rows = [json.loads(line) for line in Path(args.pit).open(encoding="utf-8")]
    ok = [row for row in rows if row.get("status") == "ok"]
    print(f"pit rows: {len(rows)}  usable: {len(ok)}  fixtures: {len({r['match_id'] for r in ok})}")

    # one representative decision point per fixture for the market baseline:
    # offset 0.25h (closest to sales cut-off) when available
    per_fixture: dict[int, dict] = {}
    for row in sorted(ok, key=lambda r: r["offset_hours"]):
        per_fixture.setdefault(row["match_id"], row)
    near_close = list(per_fixture.values())

    report: dict = {
        "generated_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc).isoformat(),
        "counts": {
            "pit_rows": len(rows),
            "usable_rows": len(ok),
            "fixtures": len(per_fixture),
            "dates": len({r["date"] for r in near_close}),
            "divisions": dict(Counter(r["division"] for r in near_close).most_common()),
        },
    }

    probs = [dict(zip(OUTCOMES, row["decision_prob"])) for row in near_close]
    actual = [row["result"] for row in near_close]
    report["market_baseline_near_close"] = {
        "n": len(near_close),
        "log_loss": round(log_loss(probs, actual), 4),
        "brier": round(brier(probs, actual), 4),
        "rps": round(rps(probs, actual), 4),
        "accuracy": round(accuracy(probs, actual), 4),
        "ece_10": round(ece(probs, actual), 4),
        "log_loss_ci": cluster_bootstrap(near_close,
                                         lambda s: log_loss([dict(zip(OUTCOMES, r["decision_prob"])) for r in s],
                                                            [r["result"] for r in s]),
                                         args.bootstrap),
        "calibration_bins": calibration_bins(probs, actual),
    }

    uniform = {"H": 1 / 3, "D": 1 / 3, "A": 1 / 3}
    report["uniform_reference"] = {
        "log_loss": round(log_loss([uniform] * len(actual), actual), 4),
        "brier": round(brier([uniform] * len(actual), actual), 4),
        "accuracy": round(accuracy([uniform] * len(actual), actual), 4),
    }

    # B. drift value after controlling for the opening level
    drift_stats = {}
    for offset in (48, 24, 12, 6, 3, 1, 0.25):
        subset = [row for row in ok if row["offset_hours"] == offset]
        if len(subset) < 30:
            drift_stats[str(offset)] = {"n": len(subset), "status": "TOO_FEW"}
            continue
        p_home = [row["opening_prob"][0] for row in subset]
        drift = [row["drift_home"] for row in subset]
        realised = [1.0 if row["result"] == "H" else 0.0 for row in subset]
        drift_stats[str(offset)] = {
            "n": len(subset),
            "spearman_opening_prob_vs_home_win": spearman(p_home, realised),
            "spearman_drift_vs_home_win": spearman(drift, realised),
            "mean_drift_home": round(statistics.mean(drift), 4),
            "mean_updates": round(statistics.mean(row["updates_used"] for row in subset), 2),
        }
    report["drift_diagnostics"] = drift_stats

    # conditional test: within tight opening-probability bands, does drift still split outcomes?
    bands = []
    ordered = sorted(near_close, key=lambda r: r["opening_prob"][0])
    size = max(20, len(ordered) // 4)
    for index in range(0, len(ordered), size):
        band = ordered[index:index + size]
        if len(band) < 20:
            continue
        band.sort(key=lambda r: r["drift_home"])
        half = len(band) // 2
        low, high = band[:half], band[half:]
        bands.append({
            "opening_prob_home_range": [round(band[0]["opening_prob"][0], 3),
                                        round(band[-1]["opening_prob"][0], 3)],
            "n": len(band),
            "shortened_home_win_rate": round(sum(1 for r in low if r["result"] == "H") / len(low), 3),
            "drifted_home_win_rate": round(sum(1 for r in high if r["result"] == "H") / len(high), 3),
            "n_shortened": len(low), "n_drifted": len(high),
        })
    report["drift_within_probability_bands"] = bands

    # C. family-level leg behaviour, labelled as leg-level only
    families = {}
    zjq = []
    for row in near_close:
        total = row["home_goals"] + row["away_goals"]
        zjq.append({"total": total, "division": row["division"], "date": row["date"]})
    if zjq:
        counts = Counter(entry["total"] for entry in zjq)
        n = len(zjq)
        over25 = sum(1 for entry in zjq if entry["total"] > 2.5) / n
        families["total_goals"] = {
            "n": n,
            "distribution": {str(k): v for k, v in sorted(counts.items())},
            "over_2_5_rate": round(over25, 4),
            "three_or_four_rate": round(sum(v for k, v in counts.items() if k in (3, 4)) / n, 4),
            "two_or_three_rate": round(sum(v for k, v in counts.items() if k in (2, 3)) / n, 4),
        }
    htft_rows = [row for row in near_close
                 if row.get("home_goals_ht") is not None and row.get("away_goals_ht") is not None]
    if htft_rows:
        def ht_result(row):
            return ("H" if row["home_goals_ht"] > row["away_goals_ht"]
                    else "A" if row["home_goals_ht"] < row["away_goals_ht"] else "D")
        joint = Counter(f"{ht_result(r)}{r['result']}" for r in htft_rows)
        families["half_full"] = {
            "n": len(htft_rows),
            "joint_counts": dict(sorted(joint.items())),
            "note": "leg-level half/full joint outcomes; no Sporttery 9-way price joined yet",
        }
    report["families"] = families

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("counts", "market_baseline_near_close")},
                     ensure_ascii=False, indent=2)[:1800])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
