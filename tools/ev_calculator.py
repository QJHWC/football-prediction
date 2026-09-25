#!/usr/bin/env python3
"""Small local calculator for football ticket EV and portfolio exposure."""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path


def parse_legs(raw: str) -> list[tuple[str, float]]:
    legs: list[tuple[str, float]] = []
    for part in raw.split("|"):
        key, odds = part.rsplit("@", 1)
        legs.append((key, float(odds)))
    return legs


def portfolio_report(path: Path) -> str:
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    total_stake = sum(float(r["stake_cny"]) for r in rows)
    total_payout = sum(float(r["payout_cny"]) for r in rows)
    net = total_payout - total_stake
    roi = net / total_stake if total_stake else 0.0

    lines = []
    lines.append("# Portfolio")
    lines.append(f"tickets: {len(rows)}")
    lines.append(f"stake: {total_stake:.2f}")
    lines.append(f"payout_if_all_hit: {total_payout:.2f}")
    lines.append(f"net_if_all_hit: {net:.2f}")
    lines.append(f"roi_if_all_hit: {roi:.2%}")
    lines.append("")
    lines.append("# Tickets")
    lines.append("ticket,stake,payout,return_multiple,breakeven_prob,legs")
    for r in rows:
        stake = float(r["stake_cny"])
        payout = float(r["payout_cny"])
        return_multiple = payout / stake
        breakeven = stake / payout
        lines.append(
            f"{r['ticket_id']},{stake:.2f},{payout:.2f},"
            f"{return_multiple:.3f},{breakeven:.2%},{r['legs']}"
        )

    payouts_by_leg: dict[str, float] = defaultdict(float)
    stakes_by_leg: dict[str, float] = defaultdict(float)
    tickets_by_leg: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        for leg, _ in parse_legs(r["legs"]):
            payouts_by_leg[leg] += float(r["payout_cny"])
            stakes_by_leg[leg] += float(r["stake_cny"])
            tickets_by_leg[leg].append(r["ticket_id"])

    lines.append("")
    lines.append("# Single-leg miss stress test")
    lines.append("leg,tickets,stake_touching_leg,payout_lost,net_if_only_this_leg_misses")
    for leg in sorted(payouts_by_leg, key=payouts_by_leg.get, reverse=True):
        scenario_payout = total_payout - payouts_by_leg[leg]
        scenario_net = scenario_payout - total_stake
        lines.append(
            f"{leg},{'|'.join(tickets_by_leg[leg])},"
            f"{stakes_by_leg[leg]:.2f},{payouts_by_leg[leg]:.2f},{scenario_net:.2f}"
        )
    return "\n".join(lines)


def value_report(path: Path) -> str:
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    sums: dict[str, float] = defaultdict(float)
    for r in rows:
        sums[r["match"]] += float(r["polymarket_raw_prob"])

    lines = []
    lines.append("# Value snapshot")
    lines.append(
        "match,outcome,signana_prob,poly_norm_prob,consensus_prob,"
        "reference_odds,breakeven_prob,ev_pct"
    )
    for r in rows:
        match = r["match"]
        signana = float(r["signana_prob"])
        poly_norm = float(r["polymarket_raw_prob"]) / sums[match]
        consensus = (signana + poly_norm) / 2
        odds = float(r["signana_odds"])
        breakeven = 1 / odds
        ev_pct = consensus * odds - 1
        lines.append(
            f"{match},{r['outcome']},{signana:.2%},{poly_norm:.2%},"
            f"{consensus:.2%},{odds:.2f},{breakeven:.2%},{ev_pct:.2%}"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tickets", type=Path)
    parser.add_argument("--value", type=Path)
    args = parser.parse_args()

    if args.tickets:
        print(portfolio_report(args.tickets))
    if args.value:
        print(value_report(args.value))


if __name__ == "__main__":
    main()
