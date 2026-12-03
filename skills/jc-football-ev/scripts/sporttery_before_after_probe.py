"""Reproduce the pre-fix and post-fix market comparison in one run.

This exists for exactly one reason: ``before_after_metrics.json`` must contain
numbers that were actually computed under both rules, not numbers copied from a
report.  The pre-fix defect (BLOCKER 1) was that ``vs_market`` compared a
candidate against a market baseline whose predictions were, for 1,158 of 1,568
international rows, a constant training-set prior rather than a price.

The probe re-runs the affected windows through the *same* fitting code and
scores each model twice:

* ``old_rule``  -- every shared row, baseline includes prior-filled rows.
* ``new_rule``  -- only rows that carry a real price; prior-filled rows excluded
                   from both sides and reported separately.

It writes nothing except the JSON asked for on ``--out``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np

import sporttery_research_models as models
import sporttery_walkforward as walk


def _bootstrap_delta(candidate, baseline, labels, *, samples=2000, seed=20260101):
    """Paired bootstrap on the per-row log-loss difference (candidate - baseline)."""
    n = len(labels)
    if n == 0:
        return None
    index = np.arange(n)
    cand = -np.log(np.clip(candidate[index, labels], 1e-12, None))
    base = -np.log(np.clip(baseline[index, labels], 1e-12, None))
    delta = cand - base
    rng = np.random.default_rng(seed)
    draws = []
    for _ in range(samples):
        pick = rng.integers(0, n, n)
        draws.append(float(delta[pick].mean()))
    draws = np.asarray(draws)
    return {
        "difference": float(delta.mean()),
        "low": float(np.percentile(draws, 2.5)),
        "high": float(np.percentile(draws, 97.5)),
        "rows": int(n),
    }


def probe(rows, *, windows, model_names, scheme="expanding"):
    built = walk.build_windows(rows, scheme=scheme)
    selected = [spec for spec in built if spec["test_season"] in windows]
    out = {"scheme": scheme, "windows": [], "models": {}}
    collected = {name: {"old": [], "new": [], "labels_old": [], "labels_new": []}
                 for name in model_names}
    market_old, market_new = [], []

    for spec in selected:
        train, valid, test = walk._partition(rows, spec)
        labels = walk.models._label_array(test)
        _, available = models._odds_matrix(test)
        market = walk.fit_and_predict("market", train, valid, test)
        baseline = market["prediction"]

        # The candidate models are scored on the same rows as the baseline so the
        # pairing holds row for row.
        for name in model_names:
            result = walk.fit_and_predict(name, train, valid, test)
            prediction = result["prediction"]
            collected[name]["old"].append(prediction)
            collected[name]["new"].append(prediction[available])
            collected[name]["labels_old"].append(labels)
            collected[name]["labels_new"].append(labels[available])
        market_old.append(baseline)
        market_new.append(baseline[available])
        out["windows"].append({
            "test_season": spec["test_season"],
            "rows": int(len(test)),
            "priced_rows": int(available.sum()),
            "prior_filled_rows": int((~available).sum()),
        })

    baseline_all = np.vstack(market_old)
    baseline_new = np.vstack(market_new)
    # All candidates are scored on identical rows, so one label vector per rule
    # is enough and it is taken from whatever the first model recorded.
    labels_old_all = np.concatenate(collected[model_names[0]]["labels_old"])
    labels_new_all = np.concatenate(collected[model_names[0]]["labels_new"])

    out["market"] = {
        "old_rule": models.evaluate(baseline_all, labels_old_all),
        "new_rule": models.evaluate(baseline_new, labels_new_all),
        "priced_rows": int(len(labels_new_all)),
        "prior_filled_rows": int(len(labels_old_all) - len(labels_new_all)),
    }
    for name in model_names:
        cand_old = np.vstack(collected[name]["old"])
        cand_new = np.vstack(collected[name]["new"])
        out["models"][name] = {
            "old_rule": {
                "metrics": models.evaluate(cand_old, labels_old_all),
                "vs_market": _bootstrap_delta(cand_old, baseline_all, labels_old_all),
            },
            "new_rule": {
                "metrics": models.evaluate(cand_new, labels_new_all),
                "vs_market": _bootstrap_delta(cand_new, baseline_new, labels_new_all),
            },
        }
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="pre/post-fix market comparison probe")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--domain", default="international", choices=("club", "international"))
    parser.add_argument("--models", default="poisson,dixon_coles,knn,frequency,elo,elo_tuned,"
                                             "sot_proxy,random_forest")
    parser.add_argument("--windows", default="", help="comma separated test seasons")
    args = parser.parse_args(argv)

    if args.domain == "international":
        import sporttery_dataset as dataset
        import sporttery_club_data as club
        db = args.db or club.DB_PATH
        rows = walk.build_feature_rows(dataset.load_matches_with_market(db_path=db),
                                       "international")
    else:
        import sporttery_club_data as club
        rows = walk.build_feature_rows(club.load_club_matches(db_path=args.db), "club")

    names = [item.strip() for item in args.models.split(",") if item.strip()]
    all_windows = walk.build_windows(rows, scheme="expanding")
    # Only windows where the market actually has a price on *both* sides are
    # relevant: without a training price there is no market model to fit, and
    # without a test price there is nothing to compare against.
    wanted = set()
    for spec in all_windows:
        train, valid, test = walk._partition(rows, spec)
        if not models._odds_matrix(train)[1].any():
            continue
        if not models._odds_matrix(test)[1].any():
            continue
        wanted.add(spec["test_season"])
    if args.windows:
        wanted &= {int(item) for item in args.windows.split(",")}

    document = probe(rows, windows=wanted, model_names=names)
    document["domain"] = args.domain
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(document, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    print(str(args.out))
    print(json.dumps({"windows": document["windows"],
                      "market_old": round(document["market"]["old_rule"]["log_loss"], 5),
                      "market_new": round(document["market"]["new_rule"]["log_loss"], 5),
                      "priced_rows": document["market"]["priced_rows"],
                      "prior_filled_rows": document["market"]["prior_filled_rows"]},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
