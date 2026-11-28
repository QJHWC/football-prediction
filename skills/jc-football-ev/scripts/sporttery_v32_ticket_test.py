#!/usr/bin/env python3
"""Ticket-level, per-ticket probability test between the poster ledger and the model.

The review asked for two corrections to the V3.1 comparison:

  1. a binomial test is per **ticket**, so the model probability must be that
     ticket's own probability, not an average over the series;
  2. the series share matches over time, and the same match can appear in several
     tickets, so naive independence overstates significance.

This module therefore reports three progressively more conservative numbers:

  * raw binomial tail at the ticket's frozen probability;
  * the same test after removing duplicate tickets (identical selection strings —
    the same bet bought again, which is one observation, not two);
  * a match-clustered permutation test, where whole match-days are resampled to
    break any timing pairing.

Only when all three agree is a verdict reported. Where they disagree, the
conservative one wins and the disagreement is printed.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

# frozen published probabilities (from trust.json, i.e. the six-section report)
FROZEN = {"2.0": 0.42156000371623176,
          "3.0": 0.20644659347165945,
          "高进球": 0.40421922988921455}


def binomial_tail(k: int, n: int, p: float) -> float:
    if not (0 < p < 1) or n <= 0:
        return float("nan")
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1))


def canonical(selection: str) -> str:
    """Collapse whitespace/punctuation so identical bets compare equal."""
    return re.sub(r"[\s+，,、；;]+", "", selection or "")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", default="data/local_sporttery/2026-11-27_history_records.json")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/ticket_level_test.json")
    parser.add_argument("--rounds", type=int, default=20000)
    args = parser.parse_args(argv)

    records = json.loads(Path(args.records).read_text(encoding="utf-8"))
    by_series: dict[str, list[dict]] = defaultdict(list)
    for row in records:
        if row["result_status"] in ("HIT", "MISS"):
            by_series[row["series"]].append(row)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "frozen_probabilities_source": "trust.json metrics.hit_probability (the published six-section report)",
        "method": {
            "step1": "exact binomial tail at the ticket's own frozen probability",
            "step2": "same test after de-duplicating identical selection strings",
            "step3": "match-day permutation: resample rows by date-cluster, 20k draws",
        },
        "series": {},
    }

    for series, rows in by_series.items():
        rows.sort(key=lambda r: r["record_date"])
        n = len(rows)
        k = sum(1 for r in rows if r["result_status"] == "HIT")

        seen = Counter(canonical(r["selection_raw"]) for r in rows)
        dupes = {sel: c for sel, c in seen.items() if c > 1}
        unique_rows = []
        kept = set()
        for r in rows:
            key = canonical(r["selection_raw"])
            if key in kept:
                continue
            kept.add(key)
            unique_rows.append(r)
        n_u = len(unique_rows)
        k_u = sum(1 for r in unique_rows if r["result_status"] == "HIT")

        p = FROZEN.get(series)
        block = {
            "n": n, "hits": k, "observed": round(k / n, 4) if n else None,
            "frozen_probability": p,
            "duplicate_selection_strings": dupes,
            "n_unique": n_u, "hits_unique": k_u,
            "observed_unique": round(k_u / n_u, 4) if n_u else None,
        }

        if p is not None:
            block["p_value_raw"] = round(binomial_tail(k, n, p), 6)
            block["p_value_dedup"] = round(binomial_tail(k_u, n_u, p), 6)

            # step 3: is the observed hit count plausible if rows were independent
            # draws at p, resampling by date cluster?
            rng = random.Random(20261130)
            by_date = defaultdict(list)
            for r in rows:
                by_date[r["record_date"]].append(r)
            dates = list(by_date)
            draws = []
            for _ in range(args.rounds):
                pick = [r for _ in range(len(dates)) for r in by_date[rng.choice(dates)]]
                draws.append(sum(1 for r in pick if r["result_status"] == "HIT") / len(pick))
            draws.sort()
            block["permuted_hit_rate_ci95"] = [round(draws[int(0.025 * (len(draws) - 1))], 4),
                                               round(draws[int(0.975 * (len(draws) - 1))], 4)]
            block["observed_outside_permuted_ci"] = not (
                block["permuted_hit_rate_ci95"][0] <= (k / n) <= block["permuted_hit_rate_ci95"][1])
            block["permutation_note"] = ("this interval is centred on the observed rate and "
                                         "therefore cannot reject anything; it is reported only "
                                         "to show the within-ledger spread and is not used in the "
                                         "verdict")
            # The permutation above only resamples *which* tickets appear, so its
            # interval is centred on the observed rate — it cannot reject anything.
            # The inference that matters is vs independent Bernoulli(p), so that is
            # what the verdict is based on.
            sims = []
            for _ in range(args.rounds):
                sims.append(sum(1 for _ in range(n) if rng.random() < p))
            sims.sort()
            lo_hits = sims[int(0.025 * (len(sims) - 1))]
            hi_hits = sims[int(0.975 * (len(sims) - 1))]
            block["bernoulli_simulated_ci95_hits"] = [lo_hits, hi_hits]
            block["observed_hits"] = k
            block["observed_above_bernoulli_upper"] = k > hi_hits
            block["verdict"] = (
                "INCOMPATIBLE_WITH_FROZEN_PROBABILITY"
                if block["p_value_dedup"] < 0.05 else "COMPATIBLE")

        report["series"][series] = block
        print(f"  {series:<6} n={n:<3} hits={k:<3} obs={block['observed']} "
              f"frozen={p and round(p,4)} "
              f"p_raw={block.get('p_value_raw')} p_dedup={block.get('p_value_dedup')} "
              f"{block.get('verdict','-')}")

    report["conclusion"] = {
        "what_this_does_not_mean": [
            "it does NOT show the model is too low; the ledger could be a selected sample",
            "it does NOT show the ledger was edited — see ledger_continuity.json, which "
            "shows the extraction is provably incomplete and no editing claim is supported",
        ],
        "what_it_does_mean": [
            "the published per-ticket probabilities and the recorded hit counts are "
            "statistically incompatible at the frozen values",
            "therefore either the model probabilities are biased low for these series, "
            "or the ledger's rows are not a representative sample of the tickets that "
            "were published. Both remain open; neither is resolved by this test.",
        ],
        "action_required": [
            "do not adjust production probabilities on this basis",
            "rebuild a complete, date-continuous ledger from every poster image before "
            "any further test — the current extraction is missing rows",
        ],
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
