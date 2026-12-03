#!/usr/bin/env python3
"""Audit that a frozen run reports ONE probability/EV path per ticket.

Why this exists: `sporttery_local.assess_match` (v1) devigs Sporttery's own
1X2 quotes, while the coherent score model (V2 shadow) derives probabilities
from a Poisson matrix. Both numbers survive into the same run directory:

  review.json   tickets[].ev / selections[].ev   -> v1 devig path, stale
  trust.json    rows[].metrics.ev                -> V2 coherent path, authoritative
  trust.json    rows[].selections[].legacy_ev    -> the v1 value, kept for comparison

Reading `review.json` (or the `legacy_*` fields) when quoting a central EV is a
silent double-count. This script makes the two paths explicit and checks the
identity `EV = p x SP - 1` on each of them separately, so a report can never
claim a value that belongs to the other path.

No model is modified; nothing is recomputed or overwritten.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

TOL = 5e-9


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def check_ticket(row: dict) -> dict:
    """Recompute both paths from the stored per-selection probabilities.

    A ticket's EV is the sum over winning states of (state probability x that
    state's payout), divided by the stake. For a single-bet ticket that collapses
    to `p x SP - 1`; for a multi-bet ticket it must not be averaged, because each
    state pays a different amount.
    """
    selections = row.get("selections") or []
    metrics = row.get("metrics") or {}
    cost = metrics.get("cost_cents")
    components = row.get("components") or []
    legacy_components = row.get("legacy_components") or []

    def state_probability(component, key):
        product = 1.0
        for index in component.get("selection_indices") or component.get("selections") or []:
            p = selections[index].get(key)
            if p is None:
                return None
            product *= p
        return product

    def coherent_ev():
        if not cost or not components:
            return None
        total = 0.0
        for comp in components:
            p = state_probability(comp, "probability")
            if p is None or comp.get("unit_gross_cents") is None:
                return None
            # `unit_gross_cents` is the 2-yuan unit prize; the multiplier is applied
            # when the ticket is aggregated, so it must be applied here too.
            total += p * comp["unit_gross_cents"] * comp.get("multiplier", 1)
        return total / cost - 1

    def legacy_ev():
        if not cost or not legacy_components:
            return None
        total = 0.0
        for comp in legacy_components:
            p = state_probability(comp, "legacy_probability")
            # `gross_if_wins_yuan` already includes the multiplier.
            gross = comp.get("gross_if_wins_yuan")
            if p is None or gross is None:
                return None
            total += p * (gross * 100.0)  # yuan -> cents
        return total / cost - 1

    coherent = coherent_ev()
    legacy = legacy_ev()
    reported = metrics.get("ev")
    legacy_selection = selections[0].get("legacy_ev") if selections else None

    return {
        "ticket_id": row.get("ticket_id"),
        "series": row.get("series_title"),
        "hit_probability": metrics.get("hit_probability"),
        "reported_metrics_ev": reported,
        "recomputed_coherent_ev": coherent,
        "recomputed_legacy_ev": legacy,
        "selection_legacy_ev": legacy_selection,
        "coherent_matches_metrics": (reported is None and coherent is None) or (
            reported is not None and coherent is not None and abs(reported - coherent) < TOL),
        "legacy_matches_selection": (legacy_selection is not None and legacy is not None
                                     and abs(legacy_selection - legacy) < 1e-7),
        # Whether the two definitions happen to agree on this ticket; independent
        # of whether either was reported.
        "paths_agree": (coherent is not None and legacy is not None
                        and abs(coherent - legacy) < TOL),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, help="frozen run directory")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    run = Path(args.run)
    trust = load(run / "trust.json")
    review = load(run / "review.json")

    rows = trust.get("rows") or []
    review_ev = {t.get("id"): t.get("ev") for t in review.get("tickets") or []}
    review_p = {}
    for ticket in review.get("tickets") or []:
        for selection in ticket.get("selections") or []:
            key = (ticket.get("id"), selection.get("match_id"), selection.get("play"),
                   selection.get("outcome"))
            review_p[key] = selection.get("probability")

    table = []
    for row in rows:
        result = check_ticket(row)
        rid = result["ticket_id"]
        result["review_json_ev"] = review_ev.get(rid)
        result["review_json_path"] = _classify(result["review_json_ev"], result)
        table.append(result)

    print(f"{'ticket':<30}{'hit':>9}{'trust.metrics.ev':>18}{'recomputed(v2)':>16}"
          f"{'legacy(v1)':>14}{'review.json.ev':>16}  path")
    for item in table:
        print(f"{item['ticket_id']:<30}"
              f"{_fmt(item['hit_probability'], percent=True):>9}"
              f"{_fmt(item['reported_metrics_ev']):>18}"
              f"{_fmt(item['recomputed_coherent_ev']):>16}"
              f"{_fmt(item['recomputed_legacy_ev']):>14}"
              f"{_fmt(item['review_json_ev']):>16}"
              f"  {item['review_json_path']}")

    problems = []
    for item in table:
        if not item["coherent_matches_metrics"]:
            problems.append(f"{item['ticket_id']}: metrics.ev != mean(p x SP) - 1 on the coherent path")
        if item["review_json_ev"] is not None and not item["paths_agree"]:
            if item["review_json_path"] == "v1_legacy":
                problems.append(f"{item['ticket_id']}: review.json still carries the v1 EV "
                                f"({item['review_json_ev']:.6f}) while trust.json reports "
                                f"{item['reported_metrics_ev']:.6f}")
    print()
    if problems:
        print("FINDINGS (quoting review.json would publish the wrong path):")
        for text in problems:
            print("  -", text)
    else:
        print("No path mixing detected: every reported EV matches the coherent path.")

    # Single-match selections: the identity must also hold per selection.
    print()
    print("per-selection identity (coherent p vs legacy p, same SP):")
    drift = 0
    for row in rows:
        for selection in row.get("selections") or []:
            p2 = selection.get("probability")
            p1 = selection.get("legacy_probability")
            if p1 is None or p2 is None or abs(p2 - p1) < 1e-12:
                continue
            drift += 1
            key = (row.get("ticket_id"), selection.get("match_id"), selection.get("play"),
                   selection.get("outcome"))
            in_review = review_p.get(key)
            which = "unknown"
            if in_review is not None:
                which = "v2" if abs(in_review - p2) < 1e-12 else (
                    "v1" if abs(in_review - p1) < 1e-12 else "neither")
            print(f"  {row.get('ticket_id'):<28} {selection.get('match_id')} "
                  f"{selection.get('play'):<5} {str(selection.get('outcome')):<4} "
                  f"sp={selection.get('sp')} v2={p2:.9f} v1={p1:.9f} review.json={which}")
    if not drift:
        print("  (no divergence)")

    payload = {"run": str(run), "tickets": table, "problems": problems}
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8")
        print(f"\nwrote {args.json_out}")
    return 0


def _classify(value, item):
    if value is None:
        return "absent" if item["reported_metrics_ev"] is None else "v2"
    target = item["reported_metrics_ev"]
    legacy = item["recomputed_legacy_ev"]
    if target is not None and abs(value - target) < TOL:
        return "v2"
    if legacy is not None and abs(value - legacy) < TOL:
        return "v1_legacy"
    return "neither"


def _fmt(value, percent=False):
    if value is None:
        return "-"
    return f"{value:+.4%}" if percent else f"{value:+.6f}"


if __name__ == "__main__":
    raise SystemExit(main())
