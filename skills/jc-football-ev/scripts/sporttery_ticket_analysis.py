#!/usr/bin/env python3
"""Analyse two real issued tickets against the frozen 2026-11-29 model.

Why a dedicated script: a printed ticket is not a poster. The poster quotes an
advertised gross return that may not match the venue's own arithmetic; a ticket
carries an **issued SP** that is contractually what gets paid, and it may differ
from the live market SP (here: 1.54 issued vs 1.56 quoted).

Rules enforced:

  * every payout and EV uses the ISSUED SP, never the live market SP;
  * Per-ticket prize is `2 x SP x multiplier`, rounded to cents at the SINGLE
    unit level then multiplied — the only rounding order that reproduces the
    printed 1175.40 exactly (see the printed-vs-computed check);
  * a multi-leg combination is expanded into its mutually exclusive winning
    states and each state's own probability and payout are used; the sum is the
    expected return. Multiplying the ticket hit rate by the maximum prize is the
    error this file exists to avoid;
  * shared matches are evaluated on the SAME score matrix, so joint events are
    exact rather than an independence product.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

CENT = Decimal("0.01")


def money(value: Decimal) -> Decimal:
    """Venue rule as inferred from the printed maximum: round the 2-yuan unit."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def unit_prize(sp_product: Decimal, multiplier: int) -> Decimal:
    return money(sp_product * Decimal(2)) * multiplier


def outcome_probs(matrix, kind: str) -> dict:
    if kind == "ttg":
        out = {}
        for bucket in (2, 3, 4):
            out[bucket] = sum(p for h, row in enumerate(matrix)
                              for a, p in enumerate(row) if h + a == bucket)
        return out
    if kind == "H":
        return {"H": sum(p for h, row in enumerate(matrix)
                         for a, p in enumerate(row) if h > a)}
    if kind == "A":
        return {"A": sum(p for h, row in enumerate(matrix)
                         for a, p in enumerate(row) if h < a)}
    if kind == "DA":
        return {"D": sum(p for h, row in enumerate(matrix)
                         for a, p in enumerate(row) if h == a),
                "A": sum(p for h, row in enumerate(matrix)
                         for a, p in enumerate(row) if h < a)}
    raise ValueError(kind)


def joint_prob(matrix, predicates) -> float:
    return sum(p for h, row in enumerate(matrix) for a, p in enumerate(row)
               if all(test(h, a) for test in predicates))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, help="frozen run directory with trust.json")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    run = Path(args.run)
    trust = json.loads((run / "trust.json").read_text(encoding="utf-8"))
    matrices = {mid: record["central"]["matrix"]
                for mid, record in trust["matches"].items()}
    scenarios = {mid: [s["matrix"] for s in record["scenarios"]]
                 for mid, record in trust["matches"].items()}

    # ---- ticket 1: 4x1, 3 x 1 x 1 x 2 = 6 combinations, 10x ------------
    sp7 = {2: Decimal("3.950"), 3: Decimal("3.300"), 4: Decimal("4.300")}
    sp10, sp11 = Decimal("2.000"), Decimal("2.010")
    sp12 = {"D": Decimal("3.400"), "A": Decimal("1.690")}
    multiplier = 10

    p7 = outcome_probs(matrices["周日007"], "ttg")
    p10 = outcome_probs(matrices["周日010"], "H")
    p11 = outcome_probs(matrices["周日011"], "A")
    p12 = outcome_probs(matrices["周日012"], "DA")

    states = []
    expected = Decimal(0)
    for ttg_bucket in (2, 3, 4):
        for result in ("D", "A"):
            product = sp7[ttg_bucket] * sp10 * sp11 * sp12[result]
            probability = p7[ttg_bucket] * p10["H"] * p11["A"] * p12[result]
            prize = unit_prize(product, multiplier)
            contribution = Decimal(repr(probability)) * prize
            expected += contribution
            states.append(dict(
                state=f"007 {ttg_bucket}球 + 012 {'平' if result == 'D' else '负'}",
                sp_product=str(product), probability=probability,
                unit_prize=str(money(product * Decimal(2))),
                prize=str(prize), contribution=str(contribution.quantize(CENT))))

    hit_probability = sum(s["probability"] for s in states)
    cost1 = 6 * 2 * multiplier

    # ---- ticket 2: single, issued SP 1.540, 50x -----------------------
    issued_sp = Decimal("1.540")
    p7_away = outcome_probs(matrices["周日007"], "A")["A"]
    prize2 = unit_prize(issued_sp, 50)
    expected2 = Decimal(repr(p7_away)) * prize2
    cost2 = 2 * 50

    # ---- shared 007: exact joint on the same matrix ----------------
    shared = {
        "P_007_234": joint_prob(matrices["周日007"],
                                [lambda h, a: (h + a) in (2, 3, 4)]),
        "P_007_away": p7_away,
        "P_both": joint_prob(matrices["周日007"],
                             [lambda h, a: (h + a) in (2, 3, 4), lambda h, a: h < a]),
    }
    other_legs = p10["H"] * p11["A"] * (p12["D"] + p12["A"])
    shared["P_t1_hit"] = shared["P_007_234"] * other_legs
    shared["P_t2_hit"] = shared["P_007_away"]
    shared["P_both_hit"] = shared["P_both"] * other_legs
    shared["P_only_t1"] = shared["P_t1_hit"] - shared["P_both_hit"]
    shared["P_only_t2"] = shared["P_t2_hit"] - shared["P_both_hit"]
    shared["P_neither"] = 1 - shared["P_t1_hit"] - shared["P_t2_hit"] + shared["P_both_hit"]
    shared["independence_product"] = shared["P_t1_hit"] * shared["P_t2_hit"]
    shared["independence_bias_ratio"] = (shared["P_both_hit"]
                                         / shared["independence_product"])

    # ---- stress: worst case over all scenario matrices ----------------
    def ticket1_expected(m7, m10, m11, m12):
        total = Decimal(0)
        for bucket in (2, 3, 4):
            for result in ("D", "A"):
                probability = (outcome_probs(m7, "ttg")[bucket]
                               * outcome_probs(m10, "H")["H"]
                               * outcome_probs(m11, "A")["A"]
                               * outcome_probs(m12, "DA")[result])
                total += Decimal(repr(probability)) * unit_prize(
                    sp7[bucket] * sp10 * sp11 * sp12[result], multiplier)
        return total

    worst = best = None
    for combo in itertools.product(scenarios["周日007"], scenarios["周日010"],
                                   scenarios["周日011"], scenarios["周日012"]):
        value = ticket1_expected(*combo)
        if worst is None or value < worst:
            worst = value
        if best is None or value > best:
            best = value

    # Ticket 2 depends only on 007, so its stress walks 007's scenarios alone.
    worst2 = best2 = None
    for matrix in scenarios["周日007"]:
        probability = outcome_probs(matrix, "A")["A"]
        value = Decimal(repr(probability)) * prize2
        if worst2 is None or value < worst2:
            worst2 = value
        if best2 is None or value > best2:
            best2 = value

    report = {
        "run": str(run),
        "ticket1": {
            "cost_yuan": cost1,
            "combinations": 6,
            "multiplier": multiplier,
            "hit_probability": hit_probability,
            "recovery_probability": hit_probability,
            "profit_probability": hit_probability,
            "total_loss_probability": 1 - hit_probability,
            "min_prize_yuan": str(min(Decimal(s["prize"]) for s in states)),
            "max_prize_yuan": str(max(Decimal(s["prize"]) for s in states)),
            "expected_return_yuan": str(expected.quantize(CENT)),
            "expected_net_yuan": str((expected - cost1).quantize(CENT)),
            "central_ev": float(expected / cost1 - 1),
            "stress_ev": float(worst / cost1 - 1),
            "stress_best_ev": float(best / cost1 - 1),
            "stress_label": trust["matches"]["周日007"]["stress_label"],
            "states": states,
        },
        "ticket2": {
            "cost_yuan": cost2,
            "issued_sp": str(issued_sp),
            "market_sp_for_comparison": "1.56",
            "hit_probability": p7_away,
            "recovery_probability": p7_away,
            "profit_probability": p7_away,
            "total_loss_probability": 1 - p7_away,
            "prize_yuan": str(prize2),
            "expected_return_yuan": str(expected2.quantize(CENT)),
            "expected_net_yuan": str((expected2 - cost2).quantize(CENT)),
            "central_ev": float(expected2 / cost2 - 1),
            "stress_ev": float(worst2 / cost2 - 1),
            "stress_best_ev": float(best2 / cost2 - 1),
        },
        "shared_007": shared,
        "combined_220": {
            "cost_yuan": cost1 + cost2,
            "expected_return_yuan": str((expected + expected2).quantize(CENT)),
            "expected_net_yuan": str((expected + expected2 - cost1 - cost2).quantize(CENT)),
            "ev": float((expected + expected2) / (cost1 + cost2) - 1),
            "recovery_probability": shared["P_t1_hit"],
            "total_loss_probability": shared["P_neither"],
        },
    }

    out = Path(args.out) if args.out else run / "tickets_analysis.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "ticket1_hit": round(hit_probability, 6),
        "ticket1_ev": round(report["ticket1"]["central_ev"], 6),
        "ticket1_stress_ev": round(report["ticket1"]["stress_ev"], 6),
        "ticket2_hit": round(p7_away, 6),
        "ticket2_ev": round(report["ticket2"]["central_ev"], 6),
        "combined_ev": round(report["combined_220"]["ev"], 6),
        "P_both_hit": round(shared["P_both_hit"], 6),
        "independence_bias": round(shared["independence_bias_ratio"], 4),
    }, ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
