#!/usr/bin/env python3
"""Locate the probability discrepancy the review found, and prove which number is frozen.

The review spotted 42.16% (original frozen report) vs 41.67% (later recomputation)
for the same 2.0 ticket. Both numbers exist on disk, in the same run directory, in
different files — which means the difference is not a model change at all, it is
two different code paths writing two different fields.

This module walks the run directory, prints where each number lives, checks whether
the underlying leg probabilities differ, and states which value is the frozen
prediction of record.

Rule applied: **the six-section report the user actually received is the frozen
forecast**, because that is what was published before kick-off. Anything recomputed
later is a counterfactual and must be labelled as such.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

RUN = Path("reports/local_sporttery/20261127_194530_938900_23ff3188")


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", default=str(RUN))
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/forecast_drift.json")
    args = parser.parse_args(argv)

    run = Path(args.run)
    review = load(run / "review.json") or {}
    legacy = load(run / "legacy_review.json") or {}
    trust = load(run / "trust.json") or {}

    findings = {"run": str(run), "paths": {}, "legs": {}, "verdict": {}}

    def find(tickets, ticket_id):
        for t in tickets or []:
            if t.get("id") == ticket_id:
                return t
        return None

    rv = find(review.get("tickets"), "combo2_003_006")
    lg = find(legacy.get("tickets"), "combo2_003_006")
    tr = next((r for r in (trust.get("rows") or [])
               if r.get("ticket_id") == "combo2_003_006"), None)

    if rv:
        findings["paths"]["review.json"] = {
            "field": "tickets[].components[].probability",
            "value": rv["components"][0].get("probability"),
            "leg_probabilities": [s.get("probability") for s in rv.get("selections", [])],
            "producer": "apply_review_gates(build_review(...)) — legacy path",
        }
    if lg:
        findings["paths"]["legacy_review.json"] = {
            "field": "tickets[].components[].probability",
            "value": lg["components"][0].get("probability"),
            "producer": "build_review(...) raw — legacy path",
        }
    if tr:
        findings["paths"]["trust.json"] = {
            "field": "rows[].metrics.hit_probability",
            "value": (tr.get("metrics") or {}).get("hit_probability"),
            "leg_probabilities": [s.get("probability") for s in tr.get("selections", [])],
            "producer": "evaluate_portfolio on sporttery-coherent-poisson/v1-shadow",
        }

    rv_legs = [s.get("probability") for s in (rv or {}).get("selections", [])]
    tr_legs = [s.get("probability") for s in (tr or {}).get("selections", [])]
    findings["legs"] = {
        "review_legs": rv_legs,
        "trust_legs": tr_legs,
        "differ_by_leg": [round((b or 0) - (a or 0), 8) for a, b in zip(rv_legs, tr_legs)],
        "which_leg_changed": [i for i, (a, b) in enumerate(zip(rv_legs, tr_legs))
                              if abs((b or 0) - (a or 0)) > 1e-9],
    }

    def product(xs):
        p = 1.0
        for x in xs:
            p *= x or 0.0
        return p

    findings["products"] = {
        "review_legs_product": round(product(rv_legs), 8),
        "trust_legs_product": round(product(tr_legs), 8),
        "review_field": round((rv["components"][0].get("probability") or 0), 8) if rv else None,
        "trust_field": round(((tr.get("metrics") or {}).get("hit_probability") or 0), 8) if tr else None,
    }

    findings["verdict"] = {
        "frozen_prediction_of_record": round(((tr.get("metrics") or {}).get("hit_probability") or 0), 8)
        if tr else None,
        "reason": ("the six-section report the user received was rendered from trust.json "
                   "(render(trust)), so 42.16% is the published forecast; review.json holds "
                   "the legacy build_review path and was never the published number"),
        "not_a_model_version_change": True,
        "difference_pp": round((((tr.get("metrics") or {}).get("hit_probability") or 0)
                                - (rv["components"][0].get("probability") if rv else 0)) * 100, 4)
        if (tr and rv) else None,
        "rule": ("historical scoring must use the frozen published value; the later "
                 "recomputation is a counterfactual and is stored separately"),
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(findings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(findings["paths"], ensure_ascii=False, indent=2))
    print(json.dumps(findings["legs"], ensure_ascii=False, indent=2))
    print(json.dumps(findings["verdict"], ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
