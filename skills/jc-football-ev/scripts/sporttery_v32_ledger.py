#!/usr/bin/env python3
"""Poster ledger statistics under the CONFIRMED definition, with the wrong ones removed.

Confirmed by the user (2026-11-28), and now treated as settled:

  * the middle table is a **daily purchase record**;
  * `中` = HIT;
  * a number = MISS, and the number is the **skip-period count**, which may be a
    **cumulative** value rather than the number of independent purchases;
  * every row's stake is 1000 CNY;
  * `收益` is the pre-kickoff advertised gross return (principal included) if it hits.

Consequences that must be enforced here:

  1. `81/124 = 65.32%` and `+27.82%` are the **observed-record** figures and stay.
  2. The "expand each skip run into N periods -> 81/196 = 41.33%" reading is
     **withdrawn**. Skip numbers are cumulative counters; they are not purchase
     counts, so they may not be added or expanded.
  3. The hit rate of a **complete continuous ledger** is therefore **UNKNOWN**,
     not 41.33% and not 65.32% applied to unobserved periods.
  4. Max skip period and max adjacent-MISS rows are reported **separately** — they
     answer different questions and must never be merged into one "streak" number.
  5. Occluded rows stay `UNVERIFIED`; a filled `中` beside `occlusion` is a
     contradiction to be recorded, not a hit to be counted.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

SERIES_ORDER = ("单关", "2.0", "3.0", "高进球", "战鹰", "半全场")


def adjacent_miss_runs(rows: list[dict]) -> int:
    """Longest run of consecutive MISS *rows* — distinct from max skip count."""
    streak = best = 0
    for row in rows:
        if row["result_status"] == "MISS":
            streak += 1
            best = max(best, streak)
        else:
            streak = 0
    return best


def binomial_tail(k: int, n: int, p: float) -> float:
    if not (0 < p < 1) or n <= 0:
        return float("nan")
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", default="data/local_sporttery/2026-11-27_history_records.json")
    parser.add_argument("--metrics", default="data/local_sporttery/2026-11-27_history_metrics.json")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/ledger_statistics.json")
    args = parser.parse_args(argv)

    records = json.loads(Path(args.records).read_text(encoding="utf-8"))
    metrics = json.loads(Path(args.metrics).read_text(encoding="utf-8"))

    by_series: dict[str, list[dict]] = defaultdict(list)
    for row in records:
        by_series[row["series"]].append(row)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "confirmed_semantics": {
            "table": "daily purchase record",
            "hit": "中",
            "miss": "a number = miss, and the number is the skip-period counter",
            "skip_counter_may_be_cumulative": True,
            "stake_per_row_yuan": 1000,
            "return": "advertised gross return including principal, if it hits",
        },
        "withdrawn_readings": [
            {"reading": "expand a skip run of N into N separate losing periods",
             "result": "81/196 = 41.33%",
             "status": "WITHDRAWN",
             "reason": ("the skip number is a cumulative counter, not a purchase count; "
                        "expanding it fabricates purchase records that were never observed")},
            {"reading": "hit rate of a complete continuous ledger",
             "status": "UNKNOWN",
             "reason": ("only observed rows can be scored; unobserved periods have no "
                        "recorded stake or result and may not be inferred from the counter")},
            {"reading": "adjacent-MISS-row count as the maximum losing streak",
             "status": "WITHDRAWN",
             "reason": ("the poster collapses a losing run into one row, so this counts "
                        "the extraction format, not the shop's streak")},
        ],
        "observed_record": {},
        "series": {},
    }

    total_settled = total_hits = 0
    total_staked = total_net = 0
    for series in SERIES_ORDER:
        rows = sorted(by_series.get(series, []), key=lambda r: r["record_date"])
        settled = [r for r in rows if r["result_status"] in ("HIT", "MISS")]
        hits = sum(1 for r in settled if r["result_status"] == "HIT")

        staked = 0.0
        net = 0.0
        for row in settled:
            stake = row.get("stake_yuan") or 1000
            staked += stake
            if row["result_status"] == "HIT":
                net += (row.get("advertised_gross_return_yuan") or 0) - stake
            else:
                net -= stake

        # the two streak statistics, kept apart on purpose
        max_skip = max(((r.get("skip_periods") or 0) for r in settled), default=0)
        max_adjacent = adjacent_miss_runs(settled)

        # contradictions: occlusion says unreadable but a result is filled in
        contradictions = [
            {"record_key": r["record_key"],
             "exclusion": r.get("exclusion"),
             "result_raw": r.get("result_raw"),
             "note": "occluded cell yet a result is present; kept UNVERIFIED, not counted"}
            for r in rows
            if r.get("exclusion") and r.get("result_raw")
        ]
        unverified = [r["record_key"] for r in rows
                      if r["result_status"] == "UNVERIFIED"]

        block = {
            "rows_total": len(rows),
            "rows_settled": len(settled),
            "hits": hits,
            "misses": len(settled) - hits,
            "pending": sum(1 for r in rows if r["result_status"] == "PENDING"),
            "unverified": len(unverified),
            "observed_hit_rate": round(hits / len(settled), 6) if settled else None,
            "staked_yuan": staked,
            "net_yuan": net,
            "reconstructed_roi": round(net / staked, 6) if staked else None,
            "max_skip_periods": max_skip,
            "max_adjacent_miss_rows": max_adjacent,
            "streak_statistics_are_different": max_skip != max_adjacent,
            "contradictory_rows": contradictions,
            "unverified_rows": unverified,
        }
        report["series"][series] = block

        total_settled += len(settled)
        total_hits += hits
        total_staked += staked
        total_net += net
        print(f"  {series:<6} settled={len(settled):<3} hits={hits:<3} "
              f"rate={block['observed_hit_rate']:.4f} "
              f"max_skip={max_skip} max_adjacent={max_adjacent} "
              f"unverified={len(unverified)} contradictions={len(contradictions)}")

    report["observed_record"] = {
        "settled": total_settled,
        "hits": total_hits,
        "observed_hit_rate": round(total_hits / total_settled, 6),
        "staked_yuan": total_staked,
        "net_yuan": total_net,
        "reconstructed_roi": round(total_net / total_staked, 6),
        "is_the_complete_ledger": False,
        "coverage_note": ("observed rows only; the ledger starts 2026-10-08 and the "
                          "counter values imply earlier unobserved periods whose stake "
                          "and result are unknown"),
    }
    report["complete_ledger_hit_rate"] = {
        "value": "UNKNOWN",
        "reason": ("skip counters do not tell us how many purchases were made, so neither "
                   "81/124 nor any expanded figure describes the full history"),
        "what_would_resolve_it": ("the shop confirming whether one MISS row equals one "
                                  "purchase or one losing run, and archiving every daily poster"),
    }

    # what can and cannot be compared against a model probability
    frozen = {"2.0": 0.42156000371623176, "3.0": 0.20644659347165945,
              "高进球": 0.40421922988921455}
    comparisons = {}
    for series, p in frozen.items():
        block = report["series"].get(series)
        if not block or not block["rows_settled"]:
            continue
        n, k = block["rows_settled"], block["hits"]
        comparisons[series] = {
            "n_observed": n,
            "hits": k,
            "observed_hit_rate": block["observed_hit_rate"],
            "frozen_probability": p,
            "p_value_observed_or_more": round(binomial_tail(k, n, p), 6),
            "usable_for_model_comparison": False,
            "why_not": ("the observed rows are not a random sample of the tickets that "
                        "were published, and the denominator that would make them "
                        "comparable is unknown"),
        }
    report["model_comparison"] = {
        "status": "NOT_PERFORMED",
        "reason": ("with the complete-ledger denominator UNKNOWN, and coverage starting "
                   "2026-10-08, an observed-record hit rate cannot be tested against a "
                   "per-ticket model probability"),
        "series_detail": comparisons,
        "explicit_prohibition": ("the withdrawn 41.33% must not be used to argue the model "
                                 "already matches real history"),
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print()
    print("observed record:", json.dumps(report["observed_record"], ensure_ascii=False))
    print("complete ledger hit rate:", report["complete_ledger_hit_rate"]["value"])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
