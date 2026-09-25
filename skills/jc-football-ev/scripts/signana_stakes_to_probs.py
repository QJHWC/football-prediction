#!/usr/bin/env python3
"""Convert Signana stake amounts into model probabilities.

Signana's public page shows a fixed stake split per match. For this workflow the
stake is only a probability signal: probability = outcome_stake / match_stake_total.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path


def parse_float(value: str | None) -> float:
    if value is None:
        return 0.0
    raw = value.strip().replace("$", "").replace(",", "")
    if not raw:
        return 0.0
    return float(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert Signana stake splits to probabilities.")
    parser.add_argument("input", type=Path, help="CSV with match,outcome,stake columns")
    parser.add_argument("--output", type=Path, help="Optional output CSV; default prints to stdout")
    parser.add_argument("--match-field", default="match")
    parser.add_argument("--outcome-field", default="outcome")
    parser.add_argument("--stake-field", default="stake")
    parser.add_argument("--odds-field", default="odds")
    parser.add_argument("--expected-total", type=float, default=10000.0)
    args = parser.parse_args()

    with args.input.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    totals: dict[str, float] = defaultdict(float)
    for row in rows:
        totals[row.get(args.match_field, "")] += parse_float(row.get(args.stake_field))

    out_rows: list[dict[str, str]] = []
    for row in rows:
        match = row.get(args.match_field, "").strip()
        outcome = row.get(args.outcome_field, "").strip()
        stake = parse_float(row.get(args.stake_field))
        total = totals.get(match, 0.0)
        prob = stake / total if total > 0 else 0.0
        notes = "stake_split_only_not_bet_size"
        if args.expected_total and abs(total - args.expected_total) > 1:
            notes += f";total={total:g}_differs_from_expected={args.expected_total:g}"
        out_rows.append(
            {
                "match": match,
                "outcome": outcome,
                "signana_stake": f"{stake:g}",
                "signana_prob": f"{prob:.6f}",
                "signana_odds": row.get(args.odds_field, "").strip(),
                "notes": notes,
            }
        )

    writer_target = args.output.open("w", newline="", encoding="utf-8") if args.output else sys.stdout
    try:
        writer = csv.DictWriter(
            writer_target,
            fieldnames=["match", "outcome", "signana_stake", "signana_prob", "signana_odds", "notes"],
        )
        writer.writeheader()
        writer.writerows(out_rows)
    finally:
        if args.output:
            writer_target.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
