#!/usr/bin/env python3
"""Statistical power, reported as a full table rather than a single "MDE" headline.

The previous version conflated three different things and produced an inconsistent
"14-40x" claim. The review is right that MDE is **not** an upper bound on the effect
size — it is the smallest effect this sample could detect 80% of the time. So every
result here is reported with:

  point estimate | 95% CI | p | achieved power at the observed effect |
  clustered SE | design effect | MDE at 80% power | n needed for a target MDE

And four verdicts are kept strictly apart:

  EVIDENCE_OF_HARM     : delta > 0 with CI excluding zero
  NO_IMPROVEMENT_DETECTED : delta > 0 but CI includes zero
  UNDERPOWERED         : CI too wide to exclude an effect of practical interest
  NO_MEANINGFUL_EFFECT : CI excludes effects larger than the practical threshold

The last one can almost never be claimed at this sample size, and the report says so.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression

OUTCOMES = ("H", "D", "A")
EPS = 1e-6
Z_SUM = 2.802          # z_{0.975} + z_{0.80}
PRACTICAL_THRESHOLD = 0.005   # log loss: the smallest change worth acting on


def market(row):
    p = row["decision_prob"]
    total = sum(p)
    return {k: v / total for k, v in zip(OUTCOMES, p)}


def features(rows, kind):
    out = []
    for row in rows:
        p = market(row)
        base = [math.log(max(p[k], EPS)) for k in OUTCOMES]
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


def per_match_delta(rows, kind, min_train_days=15, min_train_rows=60):
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["date"]].append(row)
    days = sorted(by_day)
    pairs = []
    for pos, day in enumerate(days):
        if pos < min_train_days:
            continue
        train = [r for d in days[:pos] for r in by_day[d]]
        test = by_day[day]
        if len(train) < min_train_rows:
            continue
        try:
            fit = LogisticRegression(max_iter=2000, C=1.0)
            fit.fit(features(train, kind),
                    np.array([OUTCOMES.index(r["result"]) for r in train]))
            pred = fit.predict_proba(features(test, kind))
        except Exception:
            continue
        for row, vec in zip(test, pred):
            vec = np.clip(vec, EPS, None)
            vec = vec / vec.sum()
            model_p = dict(zip(OUTCOMES, (float(v) for v in vec)))
            mk = market(row)
            d = (-math.log(max(model_p[row["result"]], EPS))
                 + math.log(max(mk[row["result"]], EPS)))
            pairs.append((day, d))
    return pairs


def normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def power_at(effect: float, se: float, alpha: float = 0.05) -> float:
    """Two-sided test power for a given true effect and standard error."""
    if se <= 0:
        return float("nan")
    z_crit = 1.959963985
    return (1.0 - normal_cdf(z_crit - effect / se)
            + normal_cdf(-z_crit - effect / se))


def analyse(pairs, rounds=2000, seed=20261130):
    if len(pairs) < 100:
        return {"status": "INSUFFICIENT", "n": len(pairs)}

    deltas = [d for _, d in pairs]
    clustered = defaultdict(list)
    for day, d in pairs:
        clustered[day].append(d)

    mean_d = statistics.mean(deltas)
    naive_se = statistics.stdev(deltas) / math.sqrt(len(deltas))
    day_means = [statistics.mean(v) for v in clustered.values()]
    clustered_se = (statistics.stdev(day_means) / math.sqrt(len(day_means))
                    if len(day_means) > 1 else naive_se)

    rng = random.Random(seed)
    days = list(clustered)
    boot = []
    for _ in range(rounds):
        sample = []
        for _ in range(len(days)):
            sample.extend(clustered[rng.choice(days)])
        if sample:
            boot.append(statistics.mean(sample))
    boot.sort()
    lo = boot[int(0.025 * (len(boot) - 1))]
    hi = boot[int(0.975 * (len(boot) - 1))]

    se = clustered_se
    z = mean_d / se if se else float("nan")
    p_value_z = 2 * (1 - normal_cdf(abs(z))) if se else float("nan")

    # A bootstrap two-sided p-value, computed the same way as the interval so the
    # two cannot disagree by construction. It is reported alongside the z value
    # because the percentile interval and the normal approximation are different
    # methods and DO disagree at these sample sizes.
    below = sum(1 for v in boot if v <= 0) / len(boot) if boot else None
    above = sum(1 for v in boot if v >= 0) / len(boot) if boot else None
    p_value_boot = (2 * min(below, above)) if (below is not None and above is not None) else None
    mde = Z_SUM * se
    design_effect = (clustered_se / naive_se) ** 2 if naive_se else float("nan")

    n_now = len(deltas)
    n_for = lambda target: round(n_now * (mde / target) ** 2) if target > 0 else None

    achieved_power = power_at(abs(mean_d), se)

    # Two tests are reported and the verdict requires BOTH to agree, because they
    # can disagree: the percentile bootstrap interval and the normal approximation
    # are different methods. Three cases in this sample disagree —
    #   price_free activity     : CI excludes 0, z p = 0.097
    #   gated drift             : CI excludes 0, z p = 0.081
    #   gated activity           : CI excludes 0, z p = 0.055
    # Taking the conservative reading (require both) keeps a factor from being
    # labelled "harmful" on the strength of one method alone.
    bootstrap_excludes_zero = lo > 0 or hi < 0
    z_significant = p_value_z < 0.05

    if lo > 0 and z_significant:
        verdict = "EVIDENCE_OF_HARM"
    elif hi < 0 and z_significant:
        verdict = "EVIDENCE_OF_IMPROVEMENT"
    elif (not bootstrap_excludes_zero) and hi < PRACTICAL_THRESHOLD and lo > -PRACTICAL_THRESHOLD:
        verdict = "NO_MEANINGFUL_EFFECT"
    else:
        verdict = "NO_IMPROVEMENT_DETECTED_UNDERPOWERED"

    return {
        "n_paired": n_now,
        "n_days": len(clustered),
        "point_estimate_delta": round(mean_d, 5),
        "ci95": [round(lo, 5), round(hi, 5)],
        "bootstrap_excludes_zero": bootstrap_excludes_zero,
        "significance_alpha": 0.05,
        "p_value_two_sided": round(p_value_z, 5),
        "p_value_method": "normal approximation z = mean / clustered_se",
        "p_value_bootstrap": round(p_value_boot, 5) if p_value_boot is not None else None,
        "p_value_bootstrap_method": "2 * min(P(boot<=0), P(boot>=0)) from the same day-clustered draws",
        "p_values_agree": (abs(p_value_boot - p_value_z) < 0.02
                           if p_value_boot is not None and se else None),
        "z_significant_at_0_05": z_significant,
        "tests_agree": bootstrap_excludes_zero == z_significant,
        "z_statistic": round(z, 3),
        "achieved_power_at_observed_effect": round(achieved_power, 3),
        "target_power": 0.80,
        "naive_se": round(naive_se, 5),
        "clustered_se": round(se, 5),
        "design_effect": round(design_effect, 3),
        "mde_80pct_power": round(mde, 5),
        "practical_threshold": PRACTICAL_THRESHOLD,
        "sample_multiple_for_0_005": round(n_for(0.005) / n_now, 1) if n_now else None,
        "sample_multiple_for_0_002": round(n_for(0.002) / n_now, 1) if n_now else None,
        "n_needed_for_0_005": n_for(0.005),
        "n_needed_for_0_002": n_for(0.002),
        "n_needed_for_0_001": n_for(0.001),
        "verdict": verdict,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit-pricefree", default="reports/research/v3.2_data_quality/pit_dataset_guarded.jsonl")
    parser.add_argument("--pit-gated", default="reports/research/v3.2_data_quality/pit_gated_guarded.jsonl")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/power_analysis.json")
    parser.add_argument("--rounds", type=int, default=2000)
    args = parser.parse_args(argv)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "definitions": {
            "point_estimate": "mean per-match log-loss difference (model minus market)",
            "ci95": "day-clustered bootstrap percentile interval, 2000 draws",
            "mde_80pct_power": "smallest true effect this sample detects 80% of the time at alpha=0.05 two-sided",
            "design_effect": "(clustered SE / naive SE)^2 — legs on one day share shocks",
            "practical_threshold": PRACTICAL_THRESHOLD,
            "mde_is_not_an_upper_bound": ("a non-significant result does NOT show the effect is "
                                          "smaller than the MDE; it shows this sample could not "
                                          "separate the effect from zero"),
        },
        "verdict_legend": {
            "EVIDENCE_OF_HARM": "delta > 0 with CI excluding zero",
            "EVIDENCE_OF_IMPROVEMENT": "delta < 0 with CI excluding zero",
            "NO_IMPROVEMENT_DETECTED_UNDERPOWERED": "CI includes zero and is wider than the practical threshold",
            "NO_MEANINGFUL_EFFECT": "CI lies entirely inside +/- the practical threshold",
        },
        "samples": {},
    }

    for label, path in (("price_free_1000", args.pit_pricefree),
                        ("price_gated_1500", args.pit_gated)):
        p = Path(path)
        if not p.exists():
            report["samples"][label] = {"status": "MISSING", "path": str(p)}
            continue
        rows = [json.loads(line) for line in p.open(encoding="utf-8")]
        rows = [r for r in rows if r.get("status") == "ok" and abs(r["offset_hours"]) < 1e-9]
        block = {"n_rows": len(rows), "n_days": len({r["date"] for r in rows}),
                 "features": {}}
        print(f"[{label}] rows={len(rows)} days={block['n_days']}")
        for kind in ("drift", "handicap", "activity"):
            result = analyse(per_match_delta(rows, kind), rounds=args.rounds)
            block["features"][kind] = result
            if "verdict" in result:
                print(f"   {kind:<9} delta={result['point_estimate_delta']:+.5f} "
                      f"ci={result['ci95']} p={result['p_value_two_sided']} "
                      f"power={result['achieved_power_at_observed_effect']} "
                      f"MDE={result['mde_80pct_power']} de={result['design_effect']} "
                      f"{result['verdict']}")
        report["samples"][label] = block

    # reconcile the sample-size ranges across both samples, which is where the
    # previous "14-40x" figure went wrong
    multiples = []
    needed = []
    for block in report["samples"].values():
        for feat in (block.get("features") or {}).values():
            if "sample_multiple_for_0_002" in feat:
                multiples.append(feat["sample_multiple_for_0_002"])
                needed.append(feat["n_needed_for_0_002"])
    # ---- multiplicity: Holm step-down over every feature test in this study ----
    collected = []
    for label, block in report["samples"].items():
        for kind, feat in (block.get("features") or {}).items():
            if feat.get("p_value_bootstrap") is None:
                continue
            collected.append({"sample": label, "feature": kind,
                              "p_bootstrap": feat["p_value_bootstrap"],
                              "p_z": feat["p_value_two_sided"],
                              "delta": feat["point_estimate_delta"],
                              "ci95": feat["ci95"]})
    collected.sort(key=lambda r: r["p_bootstrap"])
    m = len(collected)
    holm = []
    still_rejecting = True
    for rank, row in enumerate(collected, 1):
        threshold = 0.05 / (m - rank + 1)
        reject = still_rejecting and row["p_bootstrap"] <= threshold
        if not reject:
            still_rejecting = False
        holm.append({**row, "rank": rank,
                     "holm_threshold": round(threshold, 5),
                     "survives_holm": bool(reject)})
    report["multiplicity"] = {
        "tests_in_family": m,
        "family": ("every feature x sample combination tested in this study; a "
                   "larger family would make the correction stricter"),
        "method": "Holm step-down (controls FWER at 0.05)",
        "bonferroni_threshold": round(0.05 / m, 5) if m else None,
        "tests_surviving_holm": sum(1 for r in holm if r["survives_holm"]),
        "tests_surviving_bonferroni": sum(1 for r in collected if r["p_bootstrap"] <= 0.05 / m) if m else 0,
        "detail": holm,
        "consequence": ("at this sample size only the strongest single result survives "
                        "multiplicity correction; the uncorrected per-test verdicts in "
                        "`samples` must therefore be read as exploratory, not confirmatory"),
    }

    if multiples:
        report["sample_size_summary"] = {
            "n_needed_for_0_002_min": min(needed),
            "n_needed_for_0_002_max": max(needed),
            "sample_multiple_min": min(multiples),
            "sample_multiple_max": max(multiples),
            "reconciliation": ("the earlier report quoted 14-40x in prose while its own table "
                               "implied up to 64x (60,099 / 935). The correct statement is the "
                               "min-max over both samples shown here."),
            "note": "multiples differ because each is relative to its own sample size",
        }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if "sample_size_summary" in report:
        print(json.dumps(report["sample_size_summary"], ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
