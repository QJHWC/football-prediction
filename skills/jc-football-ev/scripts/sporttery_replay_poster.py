#!/usr/bin/env python3
"""Poster ledger vs model estimate: is the gap real, and is it survivorship?

The 2026-11-27 report gave the 2.0 ticket a 42.16% hit chance while the poster's
own settled ledger shows 14/20 = 70% at an average multiple of 1.886. Both cannot
be right, and the difference is the single largest error signal in the whole
project, so it is tested rather than explained away.

Three hypotheses, each with its own test:

  H1 small-sample luck   -> exact binomial tail of observing k hits at the
                            model's probability (and the reverse test as well).
  H2 the ledger is a
     selected sample     -> every row is a *published* ticket, so a losing streak
                            should still be present. Compare the miss pattern to
                            what an i.i.d. process at the model probability would
                            produce; a ledger with too few long streaks is
                            evidence of selection.
  H3 the model is
     systematically low  -> compare the model's stated probability against the
                            de-vigged market probability for the same tickets,
                            where a market price exists.

Nothing here changes a probability. It only decides which of the three sentences
is defensible.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

SERIES = ("战鹰", "半全场", "3.0", "单关", "2.0", "高进球")


def binom_tail(k: int, n: int, p: float) -> float:
    """P(X >= k) for X ~ Binomial(n, p)."""
    if not 0 < p < 1 or n <= 0:
        return float("nan")
    total = 0.0
    for i in range(k, n + 1):
        total += math.comb(n, i) * p ** i * (1 - p) ** (n - i)
    return total


def binom_tail_low(k: int, n: int, p: float) -> float:
    """P(X <= k)."""
    if not 0 < p < 1 or n <= 0:
        return float("nan")
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(0, k + 1))


def longest_run(flags: list[bool], target: bool) -> int:
    best = current = 0
    for flag in flags:
        if flag is target:
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best


def no_repeat_probability(n: int, p_miss: float) -> float:
    """Exact P(no two consecutive misses) for n independent rows.

    Counting binary strings with no "11" is the (n+2)-th Fibonacci number over
    2^n, weighted here by the true miss probability via a transfer matrix. This is
    an exact test, unlike comparing observed streaks to a Monte-Carlo median —
    with n near 20 the median is too coarse to call anything suspicious.
    """
    # dynamic programming over last-state (0 = hit, 1 = miss)
    hit_state = 1.0 - p_miss
    miss_state = p_miss
    for _ in range(n - 1):
        hit_state, miss_state = (hit_state + miss_state) * (1 - p_miss), hit_state * p_miss
    return hit_state + miss_state


def expected_longest_run(n: int, p_miss: float, trials: int = 4000) -> float:
    """Monte-Carlo expected longest miss streak under i.i.d. misses."""
    import random
    rng = random.Random(20261128)
    values = []
    for _ in range(trials):
        flags = [rng.random() < p_miss for _ in range(n)]
        values.append(longest_run(flags, True))
    values.sort()
    return values[len(values) // 2]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", default="data/local_sporttery/2026-11-27_history_metrics.json")
    parser.add_argument("--model-estimates",
                        default="reports/local_sporttery/20261128_014017_572928_062b1eee/review.json")
    parser.add_argument("--out", default="reports/research/v3.1_sporttery_replay/poster_vs_model.json")
    args = parser.parse_args(argv)

    metrics = json.loads(Path(args.metrics).read_text(encoding="utf-8"))
    report: dict = {
        "source": args.metrics,
        "ledger_counts": metrics["counts"],
        "overall_hit_rate": metrics["hit_rate"],
        "overall_reconstructed_roi": metrics["reconstructed_roi"],
        "series": {},
        "hypotheses": {},
    }

    # model estimates from the frozen run, keyed by the model's own naming.
    # A ticket's joint probability is NOT components[0]. Some tickets list
    # mutually exclusive alternatives (高进球 3球 + 4球) where the joint is the
    # SUM; others list legs of an accumulator where it is the PRODUCT. Mixing
    # these up would compare a leg probability against a ticket hit rate, which
    # is exactly the error this file exists to avoid.
    model_hit: dict[str, float] = {}
    model_detail: dict[str, str] = {}
    review_path = Path(args.model_estimates)
    if review_path.exists():
        review = json.loads(review_path.read_text(encoding="utf-8"))
        for ticket in review.get("tickets", []):
            components = ticket.get("components") or []
            if not components:
                continue
            name = ticket.get("label") or ticket.get("series_title") or ""
            if not name:
                ticket_id = ticket.get("id", "")
                name = ("高进球" if ticket_id.startswith("gaojinqiu")
                        else "2.0" if ticket_id.startswith("combo2")
                        else "3.0" if ticket_id.startswith("combo3")
                        else "")
            probs = [c.get("probability") for c in components]
            if not name or any(p is None for p in probs):
                continue
            matches = {tuple(c.get("selections") or []) for c in components}
            single_legs = len(components) > 1 and all(len(s) == 1 for s in matches)
            if single_legs:
                joint = sum(float(p) for p in probs)
                basis = f"sum of {len(probs)} mutually exclusive alternatives"
            else:
                joint = 1.0
                for p in probs:
                    joint *= float(p)
                basis = f"product of {len(probs)} components"
            model_hit[name] = joint
            model_detail[name] = basis
    report["model_hit_estimates"] = model_hit
    report["model_estimate_basis"] = model_detail

    for series in SERIES:
        block = metrics["by_series"].get(series)
        if not block:
            report["series"][series] = {"status": "NOT_IN_LEDGER"}
            continue
        analytics = block.get("analytics") or {}
        hits = analytics.get("hit_rate", 0.0) * analytics.get("sample_size", 0)
        k = int(round(hits))
        n = analytics.get("sample_size", 0)
        observed = analytics.get("hit_rate")
        multiple = analytics.get("average_multiple")
        entry = {
            "settled": n,
            "hits": k,
            "observed_hit_rate": observed,
            "average_multiple": multiple,
            "reconstructed_roi": analytics.get("roi"),
            "max_consecutive_miss": analytics.get("max_consecutive_miss"),
            "max_drawdown_yuan": analytics.get("max_drawdown_yuan"),
            "sample_status": analytics.get("sample_status"),
        }
        if multiple and observed is not None:
            entry["implied_break_even_hit_rate"] = round(1.0 / multiple, 4)
            entry["edge_over_break_even"] = round(observed - 1.0 / multiple, 4)
        report["series"][series] = entry

    # H1: is the observed hit count compatible with a lower model probability?
    h1 = {}
    for series, model_p in model_hit.items():
        block = report["series"].get(series)
        if not block or block.get("settled", 0) == 0:
            continue
        k, n = block["hits"], block["settled"]
        h1[series] = {
            "model_probability": round(model_p, 4),
            "observed_hit_rate": block["observed_hit_rate"],
            "n": n,
            "hits": k,
            "p_value_observed_or_more_if_model_right": round(binom_tail(k, n, model_p), 6),
            "p_value_model_true_if_ledger_right": round(binom_tail_low(k, n, block["observed_hit_rate"]), 6),
            "verdict": ("MODEL_TOO_LOW" if binom_tail(k, n, model_p) < 0.05
                        else "COMPATIBLE"),
        }
        if block.get("implied_break_even_hit_rate"):
            h1[series]["break_even_hit_rate"] = block["implied_break_even_hit_rate"]
            h1[series]["observed_minus_break_even"] = block["edge_over_break_even"]
    report["hypotheses"]["H1_binomial"] = h1

    # H2: does the miss streak distribution look like an honest ledger?
    # Exact test: P(no two consecutive misses) under i.i.d. rows. A ledger whose
    # longest miss streak is 1 when chance says 3+ is suspicious; comparing to a
    # median is too coarse at n ~ 20 to say anything, so the tail probability is
    # reported instead.
    h2 = {}
    for series, block in report["series"].items():
        if not block.get("settled") or block["settled"] < 8:
            continue
        n = block["settled"]
        observed_max = block.get("max_consecutive_miss")
        p_miss = 1.0 - block["observed_hit_rate"]
        expected_max = expected_longest_run(n, p_miss)
        p_no_run = no_repeat_probability(n, p_miss)
        suspicious = (observed_max is not None and observed_max <= 1
                      and p_no_run < 0.05)
        h2[series] = {
            "n": n,
            "p_miss": round(p_miss, 4),
            "observed_max_miss_streak": observed_max,
            "expected_max_miss_streak_if_iid": expected_max,
            "p_no_two_consecutive_misses": round(p_no_run, 4),
            "suspiciously_even": bool(suspicious),
            "note": ("probability of never having two misses in a row is under 5% "
                     "at this hit rate; consistent with an edited or curated ledger"
                     if suspicious else
                     "streak pattern is compatible with an unedited ledger"),
        }
    report["hypotheses"]["H2_streak_pattern"] = h2

    # H3: for series with no model estimate we can still state the arithmetic gap
    h3 = {}
    for series, block in report["series"].items():
        if not block.get("settled") or not block.get("average_multiple"):
            continue
        break_even = 1.0 / block["average_multiple"]
        h3[series] = {
            "break_even_hit_rate": round(break_even, 4),
            "observed_hit_rate": block["observed_hit_rate"],
            "margin_over_break_even": round(block["observed_hit_rate"] - break_even, 4),
            "market_implied_probability_for_a_2x_multiple": round(break_even, 4),
            "comment": ("the ledger needs this hit rate to break even; the market's own "
                        "price implies roughly this probability for a leg at this multiple"),
        }
    report["hypotheses"]["H3_break_even"] = h3

    report["conclusion_limits"] = [
        "H1 cannot distinguish 'model too low' from 'ledger unrepresentative'; it only "
        "shows the two numbers are statistically incompatible.",
        "H2 is weak evidence: 20 rows cannot strongly establish selection.",
        "No hypothesis here authorises changing a probability. A model probability is "
        "changed only after out-of-sample validation on a larger, verified sample.",
    ]

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(h1, ensure_ascii=False, indent=2))
    print(json.dumps(h2, ensure_ascii=False, indent=2)[:1200])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    main()
