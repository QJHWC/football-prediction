#!/usr/bin/env python3
"""Confidence intervals for the name-mapping error rate, and the honest verdict.

"0 mismatches out of 158" is NOT "error rate 0". This module computes the exact
Clopper-Pearson upper bound so the claim can be stated as an interval, and records
which names remain unexercised by the independent source.

It also reports the rule-of-three bound, because that is the number a reader will
reach for, and they should see both.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path

from scipy.stats import beta


def clopper_pearson(k: int, n: int, alpha: float = 0.05):
    """Exact two-sided interval for a binomial proportion."""
    if n == 0:
        return None, None
    lo = 0.0 if k == 0 else beta.ppf(alpha / 2, k, n - k + 1)
    hi = 1.0 if k == n else beta.ppf(1 - alpha / 2, k + 1, n - k)
    return float(lo), float(hi)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verification", default="reports/research/v3.2_data_quality/identity_verification.json")
    parser.add_argument("--identity", default="reports/research/v3.2_data_quality/identity_pricefree.json")
    parser.add_argument("--out", default="reports/research/v3.2_data_quality/identity_error_bound.json")
    args = parser.parse_args(argv)

    verification = json.loads(Path(args.verification).read_text(encoding="utf-8"))
    identity = json.loads(Path(args.identity).read_text(encoding="utf-8"))

    confirmed = verification["results"]["confirmed"]
    mismatch = verification["results"]["mismatch"]
    absent = verification["results"]["not_in_independent_source"]
    checked = confirmed + mismatch

    lo, hi = clopper_pearson(mismatch, checked)
    rule_of_three = 3.0 / checked if checked else None

    name_map = identity.get("name_map") or {}
    verified_names = verification.get("names_verified", 0)
    all_names = set(name_map)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fixture_level": {
            "fixtures_checked": checked,
            "fixtures_confirmed": confirmed,
            "fixtures_mismatched": mismatch,
            "fixtures_absent_from_independent_source": absent,
            "observed_mismatch_rate": round(mismatch / checked, 6) if checked else None,
            "clopper_pearson_95_upper_bound": round(hi, 6) if hi is not None else None,
            "rule_of_three_upper_bound": round(rule_of_three, 6) if rule_of_three else None,
        },
        "name_level": {
            "names_in_map": len(all_names),
            "names_exercised_by_independent_source": verified_names,
            "names_not_exercised": len(all_names) - verified_names,
        },
        "verdict": {
            "can_claim": (
                f"on {checked} independently checkable fixtures the mapped pair reproduced the "
                f"full-time score with the correct orientation every time; the 95% upper bound "
                f"on the per-fixture mapping error rate is {hi:.3f}"
                if checked else "no checkable fixtures"
            ),
            "cannot_claim": [
                "zero error rate — the interval's upper bound is not zero",
                (f"{len(all_names) - verified_names} of {len(all_names)} mapped names were never "
                 "exercised by an independent source, so they are untested rather than correct"),
                ("fixture-level confirmation does not prove every name, because one fixture "
                 "exercises only two names and an error can be masked when both sides are wrong "
                 "in a compensating way"),
                ("the anchor subset still originated from price pairing; independent sources "
                 "confirm the resulting names, they do not remove that origin"),
            ],
            "risk_if_wrong": ("a wrong name attaches another club's score to a fixture, which is "
                              "silent — every downstream statistic inherits it"),
            "recommended_next_step": ("widen coverage so all 107 names are exercised at least once, "
                                      "then report per-name confirmation rates rather than a single "
                                      "fixture-level bound"),
        },
    }

    out = Path(args.out)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["fixture_level"], ensure_ascii=False, indent=2))
    print(json.dumps(report["name_level"], ensure_ascii=False, indent=2))
    print(report["verdict"]["can_claim"])
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
